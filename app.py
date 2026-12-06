import logging
import os
import re
from contextlib import asynccontextmanager, contextmanager
from hashlib import sha256
from pathlib import Path
from secrets import compare_digest
from time import perf_counter
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST
from psycopg import Error as DatabaseError, OperationalError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

import agent_runtime
import answering
import conversations
import hybrid
import idempotency
import inventory
import orders
import schemas as dto
import streaming
from database import Database, PoolSettings
from distributed_limits import Limits, create_limits
from errors import ApiError
from observability import Observability
from pdf_library import import_pdf, read_pdf
from pdf_upload import read_upload
from reranker import LocalCrossEncoder
from security import (
    check_password, issue_token, read_token, require_active, require_supervisor,
)
from vector_store import PostgresVectorStore


ROOT = Path(__file__).resolve().parent
API_PREFIX = "/api/v1"
ACTOR_COLUMNS = "id, username, display_name, role, is_active"
COLLECTIONS = {"device": "devices", "manual": "manuals", "work_order": "work-orders"}
TRANSIENT_STATES = {"40001", "40P01", "53300", "55006", "55P03", "57014", "57P01", "57P03"}
KEY_PARAMETER = {
    "parameters": [{
        "name": "Idempotency-Key",
        "in": "header",
        "required": True,
        "schema": {"type": "string", "pattern": "^[A-Za-z0-9_-]{16,128}$"},
    }]
}
PDF_IMPORT_SCHEMA = dto.PdfImportInput.model_json_schema()
PDF_IMPORT_SCHEMA["properties"]["file"] = {"type": "string", "format": "binary"}
PDF_IMPORT_SCHEMA["required"].append("file")
PDF_IMPORT_OPENAPI = {
    **KEY_PARAMETER,
    "requestBody": {
        "required": True,
        "content": {"multipart/form-data": {"schema": PDF_IMPORT_SCHEMA}},
    },
}
logger = logging.getLogger(__name__)


def error_response(error: ApiError, headers: dict | None = None) -> JSONResponse:
    response_headers = dict(headers or {})
    if error.status_code == 401:
        response_headers["WWW-Authenticate"] = "Bearer"
    if error.status_code == 503:
        response_headers["Retry-After"] = "1"
    return JSONResponse(
        {"error": {"code": error.code, "message": error.message, "details": error.details}},
        status_code=error.status_code,
        headers=response_headers,
    )


def request_key(request: Request) -> str:
    keys = request.headers.getlist("Idempotency-Key")
    if not keys:
        raise ApiError(400, "idempotency_key_required", "写入请求需要 Idempotency-Key。")
    if len(keys) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", keys[0]):
        raise ApiError(400, "invalid_idempotency_key", "Idempotency-Key 格式错误或重复。")
    return keys[0]


class LimitedAnswerModel:
    def __init__(self, backend: answering.AnswerModel, limits: Limits) -> None:
        self.backend = backend
        self.limits = limits

    @property
    def model(self) -> str:
        return self.backend.model

    def ask(self, question, matches):
        with self.limits.model_slot():
            return self.backend.ask(question, matches)

    def stream(self, question, matches, *, cancellation=None):
        with self.limits.model_slot():
            stream = getattr(self.backend, "stream", None)
            if not callable(stream):
                return self.backend.ask(question, matches)
            return (yield from stream(question, matches, cancellation=cancellation))


class LimitedEmbedder:
    def __init__(self, backend: hybrid.EmbeddingModel, limits: Limits) -> None:
        self.backend = backend
        self.limits = limits

    @property
    def model(self) -> str:
        return self.backend.model

    def embed(self, texts: list[str]) -> list[list[float]]:
        with self.limits.model_slot():
            return self.backend.embed(texts)


def create_app(
    database_url: str | None = None,
    jwt_secret: str | None = None,
    model: answering.AnswerModel | None = None,
    embedder: hybrid.EmbeddingModel | None = None,
    *,
    pool_settings: PoolSettings | None = None,
    reranker=None,
) -> FastAPI:
    db_url = database_url if database_url is not None else os.environ.get("REPAIR_DATABASE_URL", "")
    secret = jwt_secret if jwt_secret is not None else os.environ.get("REPAIR_JWT_SECRET", "")
    db = Database(db_url, settings=pool_settings)
    limits = create_limits(
        os.environ.get("REPAIR_REDIS_URL"), key_secret=secret,
        namespace=os.environ.get("REPAIR_REDIS_NAMESPACE", "device-repair"),
        login_attempts=int(os.environ.get("REPAIR_LOGIN_LIMIT_ATTEMPTS", "20")),
        model_capacity=int(os.environ.get("REPAIR_MODEL_CONCURRENCY", "2")),
    )
    bearer = HTTPBearer(auto_error=False)
    telemetry = Observability()
    metrics_secret = os.environ.get("REPAIR_METRICS_TOKEN", "")
    allow_container = os.environ.get("REPAIR_OLLAMA_CONTAINER_NETWORK", "") == "1"
    model_url = os.environ.get("REPAIR_OLLAMA_URL", "http://127.0.0.1:11434")
    answer_backend = model if model is not None else answering.Ollama(
        os.environ.get("REPAIR_OLLAMA_MODEL", "qwen3.5:9b"),
        url=model_url, allow_container=allow_container,
    )
    embedding_name = os.environ.get("REPAIR_EMBED_MODEL", hybrid.DEFAULT_MODEL).strip()
    if embedder is None and embedding_name:
        embedder = hybrid.OllamaEmbedder(embedding_name, model_url, allow_container=allow_container)
    vector_mode = os.environ.get("REPAIR_VECTOR_STORE", "postgres")
    if vector_mode not in {"postgres", "memory"}:
        raise ValueError("REPAIR_VECTOR_STORE 必须是 postgres 或 memory。")
    vector_store = PostgresVectorStore(db.connect) if vector_mode == "postgres" else None
    answer_model = LimitedAnswerModel(answer_backend, limits)
    rerank_default = os.environ.get("REPAIR_RERANK_DEFAULT", "0")
    if rerank_default not in {"0", "1"}:
        raise ValueError("REPAIR_RERANK_DEFAULT 必须是 0 或 1。")
    model_dir = os.environ.get("REPAIR_RERANK_MODEL_DIR", "")
    if reranker is None and model_dir:
        reranker = LocalCrossEncoder(Path(model_dir))
    retriever = hybrid.HybridRetriever(
        LimitedEmbedder(embedder, limits) if embedder is not None else None,
        vector_store=vector_store,
        model_revision=os.environ.get("REPAIR_EMBED_MODEL_REVISION") or None,
        reranker=reranker,
        rerank_default=rerank_default == "1",
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if not db_url:
            raise RuntimeError("请配置 REPAIR_DATABASE_URL。")
        if len(secret.encode("utf-8")) < 32:
            raise RuntimeError("请把 REPAIR_JWT_SECRET 配置为至少 32 字节的随机密钥。")
        try:
            await run_in_threadpool(db.open)
            await run_in_threadpool(db.check_schema)
            yield
        finally:
            await run_in_threadpool(limits.close)
            await run_in_threadpool(db.close)

    application = FastAPI(title="设备手册与报修工单助手", version="3.2.0", lifespan=lifespan)
    application.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    api = APIRouter(prefix=API_PREFIX)

    @application.exception_handler(ApiError)
    async def app_error(_: Request, error: ApiError):
        return error_response(error)

    @application.exception_handler(RequestValidationError)
    async def validation_error(_: Request, error: RequestValidationError):
        details = [
            {"field": ".".join(str(part) for part in item["loc"]), "reason": item["msg"]}
            for item in error.errors()
        ]
        return error_response(ApiError(422, "validation_error", "请求参数校验失败。", details))

    @application.exception_handler(DatabaseError)
    async def database_error(_: Request, error: DatabaseError):
        state = error.sqlstate or ""
        if state.startswith("08") or state in TRANSIENT_STATES or (
            not state and isinstance(error, OperationalError)
        ):
            return error_response(ApiError(503, "temporarily_unavailable", "服务暂时不可用，请重试。"))
        logger.error("Unexpected PostgreSQL error: %s (SQLSTATE=%s)", type(error).__name__, state)
        return error_response(ApiError(500, "internal_error", "服务内部错误。"))

    @application.exception_handler(HTTPException)
    async def http_error(request: Request, error: HTTPException):
        if request.url.path.startswith("/api/"):
            code, message = (
                ("not_found", "未找到该资源。") if error.status_code == 404
                else ("http_error", "请求无法处理。")
            )
            return error_response(ApiError(error.status_code, code, message), error.headers)
        return JSONResponse({"detail": error.detail}, status_code=error.status_code, headers=error.headers)

    @application.middleware("http")
    async def response_headers(request: Request, call_next):
        started = perf_counter()
        request_id = uuid4()
        request.state.request_id = request_id
        try:
            response = await call_next(request)
        except Exception as error:
            logger.error("Unexpected request failure: %s", type(error).__name__)
            response = error_response(ApiError(500, "internal_error", "服务内部错误。"))
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Request-ID"] = str(request_id)
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        telemetry.http(request, response.status_code, str(request_id), started)
        return response

    def authenticated(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> int:
        if credentials is None:
            raise ApiError(401, "authentication_required", "请先登录。")
        return read_token(credentials.credentials, secret)

    ActorId = Annotated[int, Depends(authenticated)]

    @contextmanager
    def read(actor_id: int):
        with db.connect() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            actor = conn.execute(
                f"SELECT {ACTOR_COLUMNS} FROM users WHERE id = %s", (actor_id,),
            ).fetchone()
            yield conn, require_active(actor)

    def selected_catalog(actor_id: int, manual_id: str):
        with read(actor_id) as (conn, _):
            catalog = inventory.published_catalog(conn)
            if manual_id not in catalog.manuals:
                raise ApiError(404, "not_found", "未找到已发布的手册。")
        return catalog

    def active_for_write(connection, actor_id: int):
        actor = connection.execute(
            f"SELECT {ACTOR_COLUMNS} FROM users WHERE id = %s FOR SHARE", (actor_id,),
        ).fetchone()
        return require_active(actor)

    def record_trace(actor_id: int, result: agent_runtime.AgentOutput) -> None:
        with db.connect() as conn:
            active_for_write(conn, actor_id)
            agent_runtime.store_trace(conn, actor_id, result.trace)
        log_agent(result)

    def log_agent(result: agent_runtime.AgentOutput) -> None:
        trace = result.trace
        telemetry.agent(trace.intent, trace.status, trace.steps, str(trace.request_id), str(trace.run_id))

    def device_context(conn, actor, device_id: str, action) -> agent_runtime.RepairContext:
        started = perf_counter()
        device = inventory.get_device(conn, actor, device_id)
        resolved = round((perf_counter() - started) * 1000)
        started = perf_counter()
        active = orders.active_order_context(conn, actor, device_id)
        checked = round((perf_counter() - started) * 1000)
        order = active["visible_order"] if active is not None else None
        if order is not None:
            availability, message = "visible_order", "该机台已有活动工单，可以查看当前处理进展。"
        elif active is not None:
            availability, message = "restricted_order", "该机台已有报修在处理。如需详情，请联系主管。"
        elif device["status"] == "retired":
            availability, message = "device_unavailable", "该机台已退役，请核对设备台账。"
        else:
            availability, message = "clear", "当前未查到活动工单。"
        return agent_runtime.RepairContext(
            result=agent_runtime.RepairContextResult(
                device=device, active_order=order, availability=availability, action=action, message=message,
            ),
            steps=(
                agent_runtime.AgentStep(tool="resolve_device", elapsed_ms=resolved),
                agent_runtime.AgentStep(tool="check_active_order", elapsed_ms=checked),
            ),
        )

    def event_stream(request: Request, factory) -> StreamingResponse:
        return StreamingResponse(
            streaming.sse(factory, disconnected=request.is_disconnected),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"},
        )

    @application.get("/health/live", tags=["运行状态"])
    def liveness():
        return {"status": "ok"}

    @application.get("/health/ready", tags=["运行状态"])
    def readiness():
        try:
            db.check_schema()
            limits.check_available()
        except (ApiError, DatabaseError, RuntimeError):
            return error_response(ApiError(503, "not_ready", "依赖服务暂未就绪。"))
        return {"status": "ready"}

    @application.get("/metrics", response_class=Response, tags=["运行状态"])
    def metrics(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
        is_scraper = bool(metrics_secret and credentials) and compare_digest(
            credentials.credentials.encode(), metrics_secret.encode(),
        )
        if not is_scraper:
            with read(authenticated(credentials)) as (_, actor):
                require_supervisor(actor)
        return Response(
            telemetry.metrics(db.stats()), headers={"Content-Type": CONTENT_TYPE_LATEST, "Cache-Control": "no-store"},
        )

    def mutate(
        request: Request, actor_id: int, payload: dict, response_model, resource_kind,
        operation, *, authorize=require_supervisor, assignee_id: str | None = None,
        create: bool = False, resource_id=None,
    ) -> Response:
        with db.connect() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            conn.execute("SET LOCAL lock_timeout = '5s'")
            user_ids = sorted({actor_id, int(assignee_id) if assignee_id else actor_id})
            users = {
                user["id"]: user
                for user in conn.execute(
                    f"SELECT {ACTOR_COLUMNS} FROM users WHERE id = ANY(%s) ORDER BY id FOR SHARE",
                    (user_ids,),
                ).fetchall()
            }
            actor = require_active(users.get(actor_id))
            authorize(actor)
            key = request_key(request)

            def write() -> idempotency.WriteResult:
                assignee = users.get(int(assignee_id)) if assignee_id is not None else None
                raw = operation(conn, actor, assignee)
                result = response_model.model_validate(raw).model_dump(mode="json")
                identifier = result["id"] if resource_id is None else resource_id(result)
                status = 201 if create else 200
                location = f"{API_PREFIX}/{COLLECTIONS[resource_kind]}/{identifier}" if create else None
                return idempotency.WriteResult(status, result, resource_kind, identifier, location)

            def check_replay(kind, identifier):
                if kind == "work_order":
                    orders.check_replay(conn, actor, identifier)
                elif kind == "device":
                    inventory.get_device(conn, actor, identifier)
                else:
                    inventory.get_manual(conn, actor, identifier)

            result = idempotency.execute(
                conn, actor_id=actor_id, key=key, method=request.method,
                route=request.scope["route"].path, path=request.path_params, body=payload,
                write=write, check_replay=check_replay,
            )

        headers = {}
        if result.location:
            headers["Location"] = result.location
        if result.replayed:
            headers["Idempotency-Replayed"] = "true"
        return Response(result.body, status_code=result.status, media_type="application/json", headers=headers)

    @application.get("/", include_in_schema=False)
    def home():
        return FileResponse(
            ROOT / "static" / "index.html",
            headers={
                "Content-Security-Policy": (
                    "default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
                ),
            },
        )

    @api.post("/auth/login", response_model=dto.Token)
    def login(data: dto.LoginInput, request: Request):
        retry = limits.login_retry_after(request.client.host if request.client else "unknown")
        if retry:
            return error_response(
                ApiError(429, "rate_limited", "登录尝试过多，请稍后重试。"),
                {"Retry-After": str(retry)},
            )
        with db.connect() as conn:
            user = conn.execute(
                "SELECT id, password_hash, is_active FROM users WHERE username = %s", (data.username,),
            ).fetchone()
        check_password(user, data.password)
        return issue_token(user["id"], secret)

    @api.get("/me", response_model=dto.User)
    def me(actor_id: ActorId):
        with read(actor_id) as (_, actor):
            return {**actor, "id": str(actor["id"])}

    @api.get("/users/technicians", response_model=dto.Page[dto.Technician])
    def technicians(query: Annotated[dto.PageQuery, Query()], actor_id: ActorId):
        with read(actor_id) as (conn, actor):
            require_supervisor(actor)
            criteria = "FROM users WHERE role = 'technician' AND is_active"
            count = conn.execute(f"SELECT count(*) AS total {criteria}").fetchone()["total"]
            items = conn.execute(
                f"SELECT id::text AS id, display_name {criteria} ORDER BY users.id LIMIT %s OFFSET %s",
                (query.page_size, (query.page - 1) * query.page_size),
            ).fetchall()
            return {"items": items, "page": query.page, "page_size": query.page_size, "total": count}

    @api.get("/devices", response_model=dto.Page[dto.Device])
    def device_list(query: Annotated[dto.DeviceQuery, Query()], actor_id: ActorId):
        with read(actor_id) as (conn, actor):
            filters = query.model_dump(exclude={"page", "page_size"}, exclude_none=True)
            return inventory.list_devices(conn, actor, filters, query.page, query.page_size)

    @api.post("/devices", response_model=dto.Device, status_code=201, openapi_extra=KEY_PARAMETER)
    def device_create(data: dto.DeviceCreate, request: Request, actor_id: ActorId):
        payload = data.model_dump()
        return mutate(
            request, actor_id, payload, dto.Device, "device",
            lambda conn, actor, _: inventory.create_device(conn, actor, payload), create=True,
        )

    @api.get("/devices/{id}", response_model=dto.Device)
    def device_get(id: dto.Id, actor_id: ActorId):
        with read(actor_id) as (conn, actor):
            return inventory.get_device(conn, actor, id)

    @api.patch("/devices/{id}", response_model=dto.Device, openapi_extra=KEY_PARAMETER)
    def device_patch(id: dto.Id, data: dto.DevicePatch, request: Request, actor_id: ActorId):
        payload = data.model_dump(exclude_unset=True)
        return mutate(
            request, actor_id, payload, dto.Device, "device",
            lambda conn, actor, _: inventory.update_device(conn, actor, id, payload),
        )

    @api.post("/devices/{id}/transitions", response_model=dto.Device, openapi_extra=KEY_PARAMETER)
    def device_transition(id: dto.Id, data: dto.DeviceTransition, request: Request, actor_id: ActorId):
        payload = data.model_dump()
        return mutate(
            request, actor_id, payload, dto.Device, "device",
            lambda conn, actor, _: inventory.transition_device(conn, actor, id, payload),
        )

    @api.get("/manuals", response_model=dto.Page[dto.Manual])
    def manual_list(query: Annotated[dto.ManualQuery, Query()], actor_id: ActorId):
        with read(actor_id) as (conn, actor):
            filters = query.model_dump(exclude={"page", "page_size"}, exclude_none=True)
            return inventory.list_manuals(conn, actor, filters, query.page, query.page_size)

    @api.post("/manuals", response_model=dto.Manual, status_code=201, openapi_extra=KEY_PARAMETER)
    def manual_create(data: dto.ManualCreate, request: Request, actor_id: ActorId):
        payload = data.model_dump()
        return mutate(
            request, actor_id, payload, dto.Manual, "manual",
            lambda conn, actor, _: inventory.create_manual(conn, actor, payload), create=True,
        )

    @api.post("/manuals/import", response_model=dto.PdfImport, status_code=201, openapi_extra=PDF_IMPORT_OPENAPI)
    async def manual_import(request: Request, actor_id: ActorId):
        def check_role():
            with read(actor_id) as (_, actor):
                require_supervisor(actor)

        await run_in_threadpool(check_role)
        request_key(request)
        metadata, pdf = await read_upload(request)
        digest = sha256(pdf).hexdigest()
        return await run_in_threadpool(
            mutate, request, actor_id, {**metadata.model_dump(), "sha256": digest},
            dto.PdfImport, "manual",
            lambda conn, actor, _: import_pdf(conn, actor, metadata, pdf, digest),
            create=True, resource_id=lambda result: result["manual"]["id"],
        )

    @api.get("/manuals/{id}", response_model=dto.ManualDetail)
    def manual_get(id: dto.ManualId, actor_id: ActorId):
        with read(actor_id) as (conn, actor):
            return inventory.get_manual(conn, actor, id)

    @api.get(
        "/manuals/{id}/pdf", response_class=Response,
        responses={200: {"content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}}}},
    )
    def manual_pdf(id: dto.ManualId, actor_id: ActorId):
        with read(actor_id) as (conn, actor):
            pdf = read_pdf(conn, actor, id)
        return Response(
            pdf, media_type="application/pdf",
            headers={
                "Content-Disposition": f'inline; filename="{id}.pdf"',
                "Cross-Origin-Resource-Policy": "same-origin",
            },
        )

    @api.post("/manuals/{id}/transitions", response_model=dto.Manual, openapi_extra=KEY_PARAMETER)
    def manual_transition(id: dto.ManualId, data: dto.ManualTransition, request: Request, actor_id: ActorId):
        payload = data.model_dump()
        return mutate(
            request, actor_id, payload, dto.Manual, "manual",
            lambda conn, actor, _: inventory.transition_manual(conn, actor, id, payload),
        )

    @api.post("/search", response_model=dto.SearchResult)
    def search(data: dto.SearchInput, actor_id: ActorId):
        with read(actor_id) as (conn, _):
            return inventory.search_manual(conn, data.model_dump())

    @api.post("/ask", response_model=answering.Answer)
    def ask(data: dto.AskInput, actor_id: ActorId):
        catalog = selected_catalog(actor_id, data.manual_id)
        return answering.answer_question(catalog, data.manual_id, data.question, answer_model)

    @api.post("/ask/stream", response_class=StreamingResponse)
    def ask_stream(data: dto.AskInput, request: Request, actor_id: ActorId):
        catalog = selected_catalog(actor_id, data.manual_id)
        return event_stream(
            request,
            lambda cancel: streaming.answer_events(
                catalog, data.manual_id, data.question, answer_model, cancellation=cancel,
            ),
        )

    @api.post("/retrieve", response_model=agent_runtime.RetrieveOutput)
    def retrieve(data: agent_runtime.RetrieveInput, actor_id: ActorId):
        return agent_runtime.retrieve(
            retriever, selected_catalog(actor_id, data.manual_id), data, telemetry,
        )

    @api.post("/agent/runs", response_model=agent_runtime.AgentOutput)
    def agent_run(data: agent_runtime.AgentInput, request: Request, actor_id: ActorId):
        catalog = selected_catalog(actor_id, data.manual_id)
        result = agent_runtime.execute(
            data, catalog, retriever, answer_model, request.state.request_id, telemetry,
        )
        record_trace(actor_id, result)
        return result

    @api.post("/agent/runs/stream", response_class=StreamingResponse)
    def agent_stream(data: agent_runtime.AgentInput, request: Request, actor_id: ActorId):
        catalog = selected_catalog(actor_id, data.manual_id)
        return event_stream(
            request,
            lambda cancel: streaming.agent_events(
                data, catalog, retriever, answer_model, request.state.request_id, telemetry,
                cancellation=cancel, on_result=lambda result: record_trace(actor_id, result),
            ),
        )

    @api.get("/agent/threads", response_model=list[conversations.ThreadSummary])
    def thread_list(actor_id: ActorId, manual_id: dto.ManualId | None = None, device_id: dto.Id | None = None):
        with read(actor_id) as (conn, actor):
            return conversations.list_threads(conn, actor, manual_id, device_id)

    @api.post("/agent/threads", response_model=conversations.ThreadState, status_code=201)
    def thread_create(data: conversations.ThreadCreate, actor_id: ActorId):
        with db.connect() as conn:
            actor = active_for_write(conn, actor_id)
            return conversations.create_thread(conn, actor, data.manual_id, data.device_id)

    @api.get("/agent/threads/{thread_id}", response_model=conversations.ThreadState)
    def thread_get(thread_id: UUID, actor_id: ActorId):
        with read(actor_id) as (conn, actor):
            return conversations.get_thread(conn, actor, thread_id)

    @api.post("/agent/threads/{thread_id}/turns/stream", response_class=StreamingResponse)
    def thread_turn(thread_id: UUID, data: conversations.TurnInput, request: Request, actor_id: ActorId):
        repair = None
        with read(actor_id) as (conn, actor):
            thread = conversations.get_thread(conn, actor, thread_id)
            intent = None if data.intent == "auto" else data.intent
            action = None
            if thread.device_id is not None:
                if intent is None:
                    action = agent_runtime.auto_repair_action(data.query)
                    intent = {"report": "draft", "status": "lookup", "answer": "answer"}[action]
                else:
                    action = "report" if intent == "draft" else "answer"
            if intent == "draft":
                orders.require_create(actor)
            operation = conversations.prepare_turn(thread, data, intent=intent)
            if action is not None:
                repair = device_context(conn, actor, thread.device_id, action)
            catalog = inventory.published_catalog(conn)
            if operation.manual_id not in catalog.manuals:
                raise ApiError(404, "not_found", "未找到已发布的手册。")

        def save(result: agent_runtime.AgentOutput) -> dict:
            with db.connect() as conn:
                actor = active_for_write(conn, actor_id)
                if result.repair is not None and result.repair.active_order is not None:
                    # Order assignment may change during generation. Serve the current scope in the final event.
                    current = device_context(conn, actor, result.repair.device.id, result.repair.action)
                    result.repair = current.result
                updated = conversations.append_turn(conn, actor, thread_id, data.expected_version, data.query, result)
            log_agent(result)
            return {"thread": updated.model_dump(mode="json")}

        return event_stream(
            request,
            lambda cancel: streaming.agent_events(
                operation, catalog, retriever, answer_model, request.state.request_id, telemetry,
                cancellation=cancel, on_result=save, repair=repair,
            ),
        )

    @api.post(
        "/agent/threads/{thread_id}/confirm", response_model=conversations.ConfirmResult,
        status_code=201, openapi_extra=KEY_PARAMETER,
    )
    def thread_confirm(thread_id: UUID, data: conversations.DraftConfirm, request: Request, actor_id: ActorId):
        with db.connect() as conn:
            actor = active_for_write(conn, actor_id)
            key = request_key(request)
            result = conversations.confirm_draft(
                conn, actor, thread_id, data.draft_id, data.expected_version, data.device_id, key,
            )
        headers = {"Location": result.location} if result.location else {}
        if result.replayed:
            headers["Idempotency-Replayed"] = "true"
        return Response(result.body, status_code=result.status, media_type="application/json", headers=headers)

    @api.post("/agent/threads/{thread_id}/reject", response_model=conversations.ThreadState)
    def thread_reject(thread_id: UUID, data: conversations.DraftReject, actor_id: ActorId):
        with db.connect() as conn:
            actor = active_for_write(conn, actor_id)
            return conversations.reject_draft(conn, actor, thread_id, data.draft_id, data.expected_version)

    @api.get("/agent/runs/{run_id}", response_model=agent_runtime.AgentTrace)
    def agent_trace(run_id: UUID, actor_id: ActorId):
        with read(actor_id) as (conn, actor):
            return agent_runtime.get_trace(conn, actor, run_id)

    @api.post("/drafts", response_model=dto.Draft)
    def draft(data: dto.DraftInput, actor_id: ActorId):
        with read(actor_id) as (conn, _):
            return inventory.draft_work_order(conn, data.model_dump())

    @api.get("/work-orders", response_model=dto.Page[dto.WorkOrder])
    def order_list(query: Annotated[dto.OrderQuery, Query()], actor_id: ActorId):
        with read(actor_id) as (conn, actor):
            return orders.list_orders(conn, actor, **query.model_dump())

    @api.post("/work-orders", response_model=dto.WorkOrder, status_code=201, openapi_extra=KEY_PARAMETER)
    def order_create(data: dto.OrderCreate, request: Request, actor_id: ActorId):
        payload = data.model_dump()
        return mutate(
            request, actor_id, payload, dto.WorkOrder, "work_order",
            lambda conn, actor, _: orders.create_order(conn, actor, payload),
            authorize=orders.require_create, create=True,
        )

    @api.get("/work-orders/{id}", response_model=dto.WorkOrder)
    def order_get(id: dto.Id, actor_id: ActorId):
        with read(actor_id) as (conn, actor):
            return orders.get_order(conn, actor, id)

    @api.get("/work-orders/{id}/logs", response_model=dto.Page[dto.WorkOrderLog])
    def order_logs(id: dto.Id, query: Annotated[dto.PageQuery, Query()], actor_id: ActorId):
        with read(actor_id) as (conn, actor):
            return orders.list_logs(conn, actor, id, **query.model_dump())

    @api.post("/work-orders/{id}/transitions", response_model=dto.WorkOrder, openapi_extra=KEY_PARAMETER)
    def order_transition(id: dto.Id, data: dto.OrderTransition, request: Request, actor_id: ActorId):
        payload = data.model_dump()
        return mutate(
            request, actor_id, payload, dto.WorkOrder, "work_order",
            lambda conn, actor, assignee: orders.transition_order(conn, actor, id, payload, assignee),
            authorize=lambda actor: orders.require_transition(actor, data.action),
            assignee_id=data.assignee_id,
        )

    application.include_router(api)
    return application


app = create_app()
