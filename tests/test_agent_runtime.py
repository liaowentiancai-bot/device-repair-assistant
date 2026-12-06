from concurrent.futures import ThreadPoolExecutor
import os
from socket import socket
from threading import Event
from uuid import uuid4

from fastapi.testclient import TestClient
from pytest import fixture, raises, skip

from app import create_app
from answering import Citation, ModelReply
from conftest import TEST_SECRET
from ollama_transport import local_endpoint


PREFIX = "/api/v1"
MANUAL = "agent-test-v1"


@fixture
def published_manual(client, write_headers):
    registered = client.post(
        PREFIX + "/manuals",
        headers=write_headers(),
        json={
            "id": MANUAL, "title": "Drive manual", "model": "ATV320", "version": "1",
            "url": "https://example.com/test.pdf",
            "alarms": [
                {"code": "OBF", "summary": "DC bus overvoltage on braking.",
                 "keywords": ["直流母线过压"], "page": 7},
            ],
        },
    )
    assert registered.status_code == 201
    published = client.post(
        f"{PREFIX}/manuals/{MANUAL}/transitions", headers=write_headers(),
        json={"expected_status": "draft", "action": "publish"},
    )
    assert published.status_code == 200
    return MANUAL


def test_agent_budget_draft_and_trace_scope(client, headers, published_manual):
    body = {"manual_id": published_manual, "query": "OBF，演示记录", "intent": "draft"}
    guard = client.post(PREFIX + "/agent/runs", json={**body, "max_steps": 1}, headers=headers["employee"])
    assert guard.status_code == 200
    assert guard.json()["trace"]["status"] == "step_limit"
    assert guard.json()["draft"] is None
    assert [step["tool"] for step in guard.json()["trace"]["steps"]] == ["retrieve"]

    completed = client.post(PREFIX + "/agent/runs", json=body, headers=headers["employee"])
    assert completed.status_code == 200
    result = completed.json()
    trace = result["trace"]
    assert trace["status"] == "completed"
    assert completed.headers["X-Request-ID"] == trace["request_id"]
    assert [step["tool"] for step in trace["steps"]] == ["retrieve", "draft_from_alarm"]
    assert result["draft"]["source"]["page"] == 7
    assert result["retrieval"]["effective_strategy"] == "exact"
    assert client.get(PREFIX + "/work-orders", headers=headers["employee"]).json()["total"] == 0

    uri = PREFIX + "/agent/runs/" + trace["run_id"]
    assert client.get(uri, headers=headers["employee"]).json() == trace
    assert client.get(uri, headers=headers["supervisor"]).json() == trace
    assert client.get(uri, headers=headers["employee2"]).status_code == 404
    assert body["query"] not in str(trace)


def test_agent_refuses_unknown_actions_and_unconfirmed_candidate(client, headers, published_manual):
    body = {"manual_id": published_manual, "query": "直流母线过压", "strategy": "lexical", "intent": "draft"}
    response = client.post(PREFIX + "/agent/runs", json=body, headers=headers["employee"])
    assert response.status_code == 200
    assert response.json()["trace"]["status"] == "needs_selection"
    assert response.json()["draft"] is None
    assert client.post(PREFIX + "/agent/runs", json={**body, "intent": "create_order"},
                       headers=headers["employee"]).status_code == 422
    assert client.post(PREFIX + "/agent/runs", json={**body, "max_steps": 3},
                       headers=headers["employee"]).status_code == 422


def test_retrieval_guard_metrics_and_readiness(client, headers, published_manual):
    assert client.get("/health/live").json() == {"status": "ok"}
    assert client.get("/health/ready").json() == {"status": "ready"}
    body = {"manual_id": published_manual, "query": "ATV340 OBF何意", "strategy": "vector"}
    outcome = client.post(PREFIX + "/retrieve", json=body, headers=headers["employee"])
    assert outcome.status_code == 200
    assert outcome.json()["effective_strategy"] == "guard"
    assert outcome.json()["kind"] == "clarify"
    assert outcome.json()["matches"] == []
    assert client.post(PREFIX + "/retrieve", json=body).status_code == 401
    assert client.get("/metrics", headers=headers["employee"]).status_code == 403
    metrics = client.get("/metrics", headers=headers["supervisor"])
    assert metrics.status_code == 200
    assert 'repair_retrieval_requests_total{effective="guard",kind="clarify",requested="vector"} 1.0' in metrics.text
    assert body["query"] not in metrics.text


def test_unconfigured_embedding_is_visible_in_api(db_url, headers, published_manual, monkeypatch):
    monkeypatch.setenv("REPAIR_EMBED_MODEL", "")
    with TestClient(create_app(db_url, TEST_SECRET)) as client:
        result = client.post(
            PREFIX + "/retrieve", headers=headers["employee"],
            json={"manual_id": published_manual, "query": "直流母线过压", "strategy": "hybrid"},
        )
    assert result.status_code == 200
    assert result.json()["fallback_reason"] == "embedding_unconfigured"
    assert result.json()["effective_strategy"] == "lexical"


def test_compose_host_model_requires_explicit_opt_in():
    url = "http://host.docker.internal:11434"
    assert local_endpoint(url, allow_container=True) == url
    with raises(ValueError):
        local_endpoint(url)
    with raises(ValueError):
        local_endpoint("http://host.docker.internal:8000", allow_container=True)
    with raises(ValueError):
        local_endpoint("http://other:11434", allow_container=True)


def test_shared_http_login_and_model_budget(db_url, headers, published_manual, monkeypatch):
    redis_url = os.getenv("REPAIR_TEST_REDIS_URL")
    if not redis_url:
        skip("set REPAIR_TEST_REDIS_URL for shared HTTP limits")
    monkeypatch.setenv("REPAIR_REDIS_URL", redis_url)
    monkeypatch.setenv("REPAIR_REDIS_NAMESPACE", "repair-http-test-" + uuid4().hex)
    monkeypatch.setenv("REPAIR_LOGIN_LIMIT_ATTEMPTS", "2")
    monkeypatch.setenv("REPAIR_MODEL_CONCURRENCY", "1")
    started, release = Event(), Event()

    class SlowAnswer:
        model = "test-chat"

        def ask(self, question, matches):
            started.set()
            if not release.wait(5):
                raise RuntimeError("test failed to release the model call")
            return ModelReply(answerable=True, answer="看手册报警 OBF。", citations=[Citation(id=1, span=1)])

    class CountingEmbedder:
        model = "test-embedding"

        def __init__(self):
            self.calls = 0

        def embed(self, texts):
            self.calls += 1
            return [[1.0, 0.0] for _ in texts]

    embedding = CountingEmbedder()
    with (
        TestClient(create_app(db_url, TEST_SECRET, model=SlowAnswer(), embedder=embedding)) as first,
        TestClient(create_app(db_url, TEST_SECRET, model=SlowAnswer(), embedder=embedding)) as second,
    ):
        bad_login = {"username": "missing", "password": "invalid"}
        assert first.post(PREFIX + "/auth/login", json=bad_login).status_code == 401
        assert second.post(PREFIX + "/auth/login", json=bad_login).status_code == 401
        blocked = first.post(PREFIX + "/auth/login", json=bad_login)
        assert blocked.status_code == 429 and int(blocked.headers["Retry-After"]) > 0

        authorization = headers["employee"]
        question = {"manual_id": published_manual, "question": "直流母线过压"}
        vector = {"manual_id": published_manual, "query": question["question"], "strategy": "vector"}
        with ThreadPoolExecutor(max_workers=1) as threads:
            pending = threads.submit(first.post, PREFIX + "/ask", json=question, headers=authorization)
            try:
                assert started.wait(3)
                busy = second.post(PREFIX + "/retrieve", json=vector, headers=authorization)
                assert busy.status_code == 503 and busy.json()["error"]["code"] == "model_busy"
                assert embedding.calls == 0
                exact = second.post(PREFIX + "/ask", json={**question, "question": "OBF"}, headers=authorization)
                assert exact.json()["status"] == "exact"
            finally:
                release.set()
            assert pending.result(timeout=6).json()["status"] == "answered"

        resumed = second.post(PREFIX + "/retrieve", json=vector, headers=authorization)
        assert resumed.status_code == 200
        assert resumed.json()["effective_strategy"] == "vector"
        assert embedding.calls == 2
        metrics = first.get("/metrics", headers=headers["supervisor"])
        assert "repair_db_pool_connections" in metrics.text


def test_redis_outage_preserves_authenticated_exact_lookup(db_url, headers, published_manual, monkeypatch):
    with socket() as unreachable:
        unreachable.bind(("127.0.0.1", 0))
        monkeypatch.setenv("REPAIR_REDIS_URL", f"redis://127.0.0.1:{unreachable.getsockname()[1]}/0")
        with TestClient(create_app(db_url, TEST_SECRET)) as client:
            assert client.get("/health/ready").status_code == 503
            login = client.post(PREFIX + "/auth/login", json={"username": "employee", "password": "anything"})
            assert login.status_code == 503 and login.json()["error"]["code"] == "limits_unavailable"
            exact = client.post(
                PREFIX + "/ask", headers=headers["employee"],
                json={"manual_id": published_manual, "question": "OBF"},
            )
            assert exact.status_code == 200 and exact.json()["status"] == "exact"
