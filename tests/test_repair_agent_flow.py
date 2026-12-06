import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import httpx
import pytest

import inventory
from database import connect


PREFIX = "/api/v1"
MANUAL = "repair-atv320-new"
REPORT = "现场显示 OCF，一启动就停机，帮我报修"
STATUS = "这台机有没有活动工单？"


@pytest.fixture
def machines(db_url):
    with connect(db_url) as conn:
        supervisor = conn.execute("SELECT id, role FROM users WHERE username = 'supervisor'").fetchone()
        for manual_id, model, version, page in (
            ("repair-atv320-old", "ATV320", "5", 2),
            (MANUAL, "ATV320", "6", 12),
            ("repair-other-model", "ATV340", "7", 22),
        ):
            inventory.create_manual(conn, supervisor, {
                "id": manual_id, "model": model, "version": version, "title": f"{model} edition {version}",
                "url": "https://example.org/drive.pdf",
                "alarms": [{"code": "OCF", "summary": "过电流。检查电机和传动负载。", "keywords": ["电流过大"],
                            "page": page, "excerpt": "Overcurrent"}],
            })
            inventory.transition_manual(conn, supervisor, manual_id, {"expected_status": "draft", "action": "publish"})
            # Distinct publication times establish which edition wins regardless of its ID.
            offset = int(version)
            conn.execute(
                "UPDATE manuals SET updated_at = updated_at + %s * interval '1 second' WHERE id = %s",
                (offset, manual_id),
            )
        return tuple(
            inventory.create_device(conn, supervisor, {
                "asset_code": asset, "name": f"车间变频器 {asset}", "model": model, "location": "测试车间",
            })["id"]
            for asset, model in (("AGENT-01", "ATV320"), ("AGENT-02", "ATV320"), ("AGENT-03", "ATV12"))
        )


def _start(client, auth, device):
    response = client.post(PREFIX + "/agent/threads", headers=auth, json={"device_id": device})
    assert response.status_code == 201, response.text
    thread = response.json()
    assert (thread["device_id"], thread["manual_id"], thread["version"]) == (device, MANUAL, 0)
    return thread


def _turn(client, auth, thread, query):
    response = client.post(
        f"{PREFIX}/agent/threads/{thread['id']}/turns/stream",
        headers=auth, json={"query": query, "expected_version": thread["version"]},
    )
    assert response.status_code == 200, response.text
    events = []
    for block in response.text.strip().split("\n\n"):
        if block.startswith("event: "):
            event, data = block.split("\n", 1)
            events.append((event.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    assert events[-1] == ("done", {"ok": True}), response.text
    assert events[0] == ("progress", {"phase": "checking_device"})
    return dict(events)["final"]


def _confirm(client, thread, auth, *, device_id=None):
    return client.post(
        f"{PREFIX}/agent/threads/{thread['id']}/confirm", headers=auth,
        json={
            "draft_id": thread["pending_draft"]["id"], "expected_version": thread["version"],
            "device_id": device_id or thread["device_id"],
        },
    )


def _written_state(db_url, device):
    with connect(db_url) as conn:
        return conn.execute(
            """
            SELECT devices.status,
                (SELECT count(*) FROM work_orders WHERE device_id = devices.id) AS orders,
                (SELECT count(*) FROM work_order_logs AS log JOIN work_orders AS work ON work.id = log.work_order_id
                 WHERE work.device_id = devices.id AND log.action = 'create') AS create_logs
            FROM devices WHERE id = %s
            """,
            (device,),
        ).fetchone()


def test_report_agent_binds_machine_and_replays_after_lost_reply(
    client, db_url, headers, write_headers, machines, monkeypatch,
):
    device, same_model, _ = machines
    thread = _start(client, headers["employee"], device)
    result = _turn(client, headers["employee"], thread, REPORT)
    assert result["repair"]["action"] == "report"
    assert result["repair"]["availability"] == "clear"
    assert result["draft"]["source"]["page"] == 12
    assert [step["tool"] for step in result["trace"]["steps"]] == [
        "resolve_device", "check_active_order", "retrieve", "draft_from_alarm",
    ]
    pending = result["thread"]
    assert _written_state(db_url, device) == {"status": "operational", "orders": 0, "create_logs": 0}
    rejected = _confirm(client, pending, write_headers("employee"), device_id=same_model)
    assert (rejected.status_code, rejected.json()["error"]["code"]) == (409, "thread_device_mismatch")
    assert _written_state(db_url, same_model)["orders"] == 0

    # Throw away the first HTTP reply after the app has committed the confirmation transaction.
    transport = client._transport
    handle = transport.handle_request
    first = []

    def lose_confirmation(request):
        response = handle(request)
        if request.url.path.endswith("/confirm") and not first:
            first.append((response.status_code, response.read(), response.headers["Location"]))
            response.close()
            raise httpx.ReadError("response lost after commit", request=request)
        return response

    monkeypatch.setattr(transport, "handle_request", lose_confirmation)
    confirmation_headers = write_headers("employee")
    with pytest.raises(httpx.ReadError, match="response lost"):
        _confirm(client, pending, confirmation_headers)
    assert _written_state(db_url, device) == {"status": "fault_reported", "orders": 1, "create_logs": 1}
    replay = _confirm(client, pending, confirmation_headers)
    assert (replay.status_code, replay.content, replay.headers["Location"]) == first[0]
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert _written_state(db_url, device)["create_logs"] == 1


def test_agent_short_circuits_and_respects_order_visibility(client, headers, write_headers, machines):
    device = machines[0]
    initial = _turn(client, headers["employee"], _start(client, headers["employee"], device), REPORT)
    approved = _confirm(client, initial["thread"], write_headers("employee"))
    assert approved.status_code == 201
    existing_id = approved.json()["work_order"]["id"]

    for user, question, availability in (
        ("employee", STATUS, "visible_order"),
        ("employee2", REPORT, "restricted_order"),
        ("supervisor", STATUS, "visible_order"),
        ("tech", STATUS, "restricted_order"),
    ):
        auth = headers[user]
        thread = _start(client, auth, device)
        result = _turn(client, auth, thread, question)
        assert result["repair"]["availability"] == availability
        link = {"id": existing_id, "status": "submitted"} if availability == "visible_order" else None
        assert result["repair"]["active_order"] == link
        assert result["draft"] is None and result["retrieval"]["matches"] == []
        assert [step["tool"] for step in result["trace"]["steps"]] == ["resolve_device", "check_active_order"]
        saved = client.get(f"{PREFIX}/agent/threads/{thread['id']}", headers=auth).json()
        assert saved["turns"][-1]["result"]["repair"].get("active_order") is None


def test_two_reporters_confirming_separate_threads_create_one_order(
    client, db_url, headers, write_headers, machines,
):
    device = machines[0]
    pending = []
    for user in ("employee", "employee2"):
        auth = headers[user]
        result = _turn(client, auth, _start(client, auth, device), REPORT)
        assert result["thread"]["pending_draft"] and result["repair"]["availability"] == "clear"
        pending.append((result["thread"], write_headers(user)))

    together = Barrier(2)

    def confirm(item):
        thread, auth = item
        together.wait(timeout=5)
        return _confirm(client, thread, auth)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(confirm, pending))
    assert sorted(response.status_code for response in responses) == [201, 409]
    loser = next(i for i, response in enumerate(responses) if response.status_code == 409)
    assert responses[loser].json()["error"] == {
        "code": "active_work_order_exists", "message": "该设备已有活动工单", "details": [],
    }
    thread, auth = pending[loser]
    retained = client.get(f"{PREFIX}/agent/threads/{thread['id']}", headers=auth).json()
    assert retained["pending_draft"]["id"] == thread["pending_draft"]["id"]
    assert _written_state(db_url, device) == {"status": "fault_reported", "orders": 1, "create_logs": 1}


def test_bound_agent_checks_manual_scope_and_draft_role(client, headers, machines):
    device, _, without_manual = machines
    auth = headers["tech"]
    missing = client.post(PREFIX + "/agent/threads", headers=auth, json={"device_id": without_manual})
    assert (missing.status_code, missing.json()["error"]["code"]) == (409, "missing_device_manual")
    mismatch = client.post(
        PREFIX + "/agent/threads", headers=auth, json={"device_id": device, "manual_id": "repair-other-model"},
    )
    assert (mismatch.status_code, mismatch.json()["error"]["code"]) == (409, "device_manual_mismatch")
    thread = _start(client, auth, device)
    result = _turn(client, auth, thread, "OCF 是什么故障？")
    assert result["repair"]["action"] == "answer"
    assert result["answer"]["sources"][0]["source"]["page"] == 12
    latest = result["thread"]
    forbidden = client.post(
        f"{PREFIX}/agent/threads/{thread['id']}/turns/stream", headers=auth,
        json={"query": REPORT, "expected_version": latest["version"]},
    )
    assert forbidden.status_code == 403
    listed = client.get(PREFIX + "/agent/threads", params={"device_id": device}, headers=auth).json()
    assert [item["id"] for item in listed] == [thread["id"]]
    assert client.get(f"{PREFIX}/agent/threads/{thread['id']}", headers=headers["employee"]).status_code == 404
