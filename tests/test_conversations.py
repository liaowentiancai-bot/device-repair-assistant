import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest

import agent_runtime
import conversations
import inventory
from database import connect
from errors import ApiError
from hybrid import HybridRetriever
from observability import Observability


MANUAL_ID = "thread-manual"
_KEY = "conversation-approval-test-01"


def _actor(conn, username="employee"):
    return conn.execute(
        "SELECT id, username, display_name, role, is_active FROM users WHERE username = %s FOR SHARE",
        (username,),
    ).fetchone()


@pytest.fixture
def prepared_scene(db_url):
    with connect(db_url) as conn:
        supervisor = _actor(conn, "supervisor")
        inventory.create_manual(conn, supervisor, {
            "id": MANUAL_ID, "title": "ATV320 工单手册", "model": "ATV320", "version": "6",
            "url": "https://example.org/atv320.pdf", "alarms": [{
                "code": "OCF", "summary": "过电流。检查电机和传动负载。", "keywords": ["电流过大"],
                "page": 5, "excerpt": "Overcurrent",
            }, {
                "code": "OBF", "summary": "直流母线过电压。", "keywords": ["制动过快"], "page": 7,
            }],
        })
        inventory.transition_manual(conn, supervisor, MANUAL_ID, {"action": "publish", "expected_status": "draft"})
        device = inventory.create_device(conn, supervisor, {
            "asset_code": "THREAD-DEVICE-1", "name": "线程测试变频器", "model": "ATV320", "location": "测试台",
        })
    return device["id"]


def _output(conn, query="OCF", intent="answer"):
    return agent_runtime.execute(
        agent_runtime.AgentInput(manual_id=MANUAL_ID, query=query, intent=intent),
        inventory.published_catalog(conn), HybridRetriever(None), None, uuid4(), Observability(),
    )


def _pending_thread(db_url):
    with connect(db_url) as conn:
        actor = _actor(conn)
        thread = conversations.create_thread(conn, actor, MANUAL_ID)
        output = _output(conn, "OCF 电机电流过大", "draft")
        return conversations.append_turn(conn, actor, thread.id, 0, "OCF 电机电流过大", output)


def _approve(db_url, thread, device_id, *, key=_KEY, username="employee"):
    with connect(db_url) as conn:
        return conversations.confirm_draft(
            conn, _actor(conn, username), thread.id, thread.pending_draft.id, thread.version, device_id, key,
        )


def _assert_error(error, status, code):
    assert (error.value.status_code, error.value.code) == (status, code)


def test_owner_scope_and_bounded_followup(db_url, prepared_scene):
    with connect(db_url) as conn:
        owner = _actor(conn)
        thread = conversations.create_thread(conn, owner, MANUAL_ID)
        for version in range(conversations.HISTORY_LIMIT + 2):
            thread = conversations.append_turn(conn, owner, thread.id, version, "OCF", _output(conn))
        assert len(thread.turns) == conversations.HISTORY_LIMIT
        assert thread.turns[0].version == 3
        assert thread.turns[-1].version == thread.version
        assert [item.id for item in conversations.list_threads(conn, owner, MANUAL_ID)] == [thread.id]

        data = conversations.TurnInput(expected_version=thread.version, query="那怎么处理？", intent="answer", rerank=True)
        assert conversations.prepare_turn(thread, data).query == "OCF。那怎么处理？"
        assert conversations.prepare_turn(thread, data).rerank is True
        explicit = data.model_copy(update={"query": "那 OBF 怎么处理？"})
        assert conversations.prepare_turn(thread, explicit).query == "那 OBF 怎么处理？"
        with pytest.raises(ApiError) as stale:
            conversations.prepare_turn(thread, data.model_copy(update={"expected_version": 0}))
        _assert_error(stale, 409, "version_conflict")

    for username in ("employee2", "supervisor"):
        with connect(db_url) as conn:
            actor = _actor(conn, username)
            assert conversations.list_threads(conn, actor) == []
            with pytest.raises(ApiError) as hidden:
                conversations.get_thread(conn, actor, thread.id)
            _assert_error(hidden, 404, "not_found")


def test_false_references_never_persist(db_url, prepared_scene):
    with connect(db_url) as conn:
        owner = _actor(conn)
        thread = conversations.create_thread(conn, owner, MANUAL_ID)
        output = _output(conn)
        draft = _output(conn, intent="draft")
    fake_answer = output.answer.model_copy(update={"quotes": ["不存在的手册引文"]})
    fake = output.model_copy(update={"answer": fake_answer})
    with pytest.raises(ApiError) as invalid, connect(db_url) as conn:
        conversations.append_turn(conn, _actor(conn), thread.id, 0, "OCF", fake)
    _assert_error(invalid, 500, "invalid_agent_evidence")
    changed = draft.draft.model_copy(update={"source": draft.draft.source.model_copy(update={"page": 888})})
    with pytest.raises(ApiError) as invalid, connect(db_url) as conn:
        conversations.append_turn(conn, _actor(conn), thread.id, 0, "OCF", draft.model_copy(update={"draft": changed}))
    _assert_error(invalid, 500, "invalid_agent_evidence")
    with connect(db_url) as conn:
        state = conversations.get_thread(conn, _actor(conn), thread.id)
        assert (state.version, state.turns, state.pending_draft) == (0, [], None)
        assert conn.execute("SELECT count(*) AS total FROM agent_runs").fetchone()["total"] == 0


def test_draft_stays_read_only_until_confirmation_and_cannot_be_consumed_twice(db_url, prepared_scene):
    thread = _pending_thread(db_url)
    with connect(db_url) as conn:
        assert conn.execute("SELECT count(*) AS total FROM work_orders").fetchone()["total"] == 0
    request = conversations.TurnInput(expected_version=thread.version, query="OCF", intent="answer")
    with pytest.raises(ApiError) as pending:
        conversations.prepare_turn(thread, request)
    _assert_error(pending, 409, "draft_pending")
    with pytest.raises(ApiError) as hidden:
        _approve(db_url, thread, prepared_scene, username="employee2")
    _assert_error(hidden, 404, "not_found")

    first = _approve(db_url, thread, prepared_scene)
    replay = _approve(db_url, thread, prepared_scene)
    assert first.status == 201 and not first.replayed
    assert replay.replayed and replay.body == first.body and replay.location == first.location
    result = json.loads(first.body)
    order = result["work_order"]
    assert (order["manual_id"], order["alarm_code"], order["source"]["page"]) == (MANUAL_ID, "OCF", 5)
    assert order["observation"] == thread.pending_draft.draft.observation
    assert result["version"] == 2
    with pytest.raises(ApiError) as stale:
        _approve(db_url, thread, prepared_scene, key="conversation-other-key-01")
    _assert_error(stale, 409, "version_conflict")

    with connect(db_url) as conn:
        state = conversations.get_thread(conn, _actor(conn), thread.id)
        assert state.pending_draft is None and state.last_draft.status == "confirmed"
        assert state.last_draft.work_order_id == order["id"]
        assert conn.execute("SELECT count(*) AS total FROM work_order_logs").fetchone()["total"] == 1
        assert conn.execute("SELECT status FROM devices WHERE id = %s", (prepared_scene,)).fetchone()["status"] == "fault_reported"


def test_failed_confirmation_rolls_back_all_side_effects(db_url, prepared_scene, monkeypatch):
    thread = _pending_thread(db_url)

    def fail(_conn, *_args):
        raise ApiError(500, "test_rollback", "Force a failure after writing the order")

    with monkeypatch.context() as patch:
        patch.setattr(conversations, "_resolve", fail)
        with pytest.raises(ApiError) as forced:
            _approve(db_url, thread, prepared_scene)
        _assert_error(forced, 500, "test_rollback")

    with connect(db_url) as conn:
        latest = conversations.get_thread(conn, _actor(conn), thread.id)
        assert latest.pending_draft == thread.pending_draft and latest.version == thread.version
        assert conn.execute("SELECT count(*) AS total FROM work_orders").fetchone()["total"] == 0
        assert conn.execute("SELECT count(*) AS total FROM work_order_logs").fetchone()["total"] == 0
        assert conn.execute("SELECT count(*) AS total FROM idempotency_records WHERE key = %s", (_KEY,)).fetchone()["total"] == 0
        assert conn.execute("SELECT status FROM devices WHERE id = %s", (prepared_scene,)).fetchone()["status"] == "operational"
    assert _approve(db_url, thread, prepared_scene).status == 201


def test_parallel_different_keys_allow_only_one_confirmation(db_url, prepared_scene):
    thread = _pending_thread(db_url)
    barrier = Barrier(2)

    def submit(key):
        barrier.wait(timeout=5)
        try:
            return _approve(db_url, thread, prepared_scene, key=key).status
        except ApiError as error:
            assert error.code == "version_conflict"
            return error.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(submit, (_KEY, "conversation-other-key-02")))
    assert sorted(statuses) == [201, 409]


def test_reject_uses_cas_and_leaves_order_unwritten(db_url, prepared_scene):
    pending = _pending_thread(db_url)
    with connect(db_url) as conn:
        updated = conversations.reject_draft(conn, _actor(conn), pending.id, pending.pending_draft.id, pending.version)
        assert updated.version == 2 and updated.pending_draft is None
        assert updated.last_draft.status == "rejected" and updated.last_draft.work_order_id is None
        assert conn.execute("SELECT count(*) AS total FROM work_orders").fetchone()["total"] == 0
