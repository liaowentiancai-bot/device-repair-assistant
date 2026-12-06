from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

import orders
from database import connect
from errors import ApiError


API = "/api/v1"


def create_device(client, write_headers):
    response = client.post(
        f"{API}/devices",
        headers=write_headers("supervisor"),
        json={"asset_code": "PUMP-001", "name": "循环泵", "model": "P100", "location": "车间 A"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def order_body(device):
    return {
        "device_id": device["id"],
        "title": "循环泵报警",
        "observation": "设备启动后立即停止",
        "description": "请检查循环泵并记录处理结果。",
    }


def create_order(client, write_headers, device):
    response = client.post(f"{API}/work-orders", headers=write_headers("employee"), json=order_body(device))
    assert response.status_code == 201, response.text
    return response.json()


def transition(client, write_headers, username, order, action, *, key=None, **fields):
    return client.post(
        f"{API}/work-orders/{order['id']}/transitions",
        headers=write_headers(username, key),
        json={"action": action, "expected_version": order["version"], **fields},
    )


def actor_id(client, headers, username):
    response = client.get(f"{API}/me", headers=headers[username])
    assert response.status_code == 200, response.text
    return response.json()["id"]


def assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


def assert_device(client, headers, device, status, version):
    response = client.get(f"{API}/devices/{device['id']}", headers=headers["supervisor"])
    assert response.status_code == 200, response.text
    assert (response.json()["status"], response.json()["version"]) == (status, version)


def race(*calls):
    barrier = Barrier(len(calls))

    def request(call):
        barrier.wait(timeout=10)
        return call()

    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        futures = [pool.submit(request, call) for call in calls]
        return [future.result(timeout=15) for future in futures]


def test_work_order_state_machine_and_linked_device(client, headers, write_headers):
    device = create_device(client, write_headers)
    order = create_order(client, write_headers, device)
    order_url = f"{API}/work-orders/{order['id']}"
    assert order["reporter_id"] == actor_id(client, headers, "employee")
    assert (order["status"], order["version"], order["ended_at"], order["source"]) == ("submitted", 1, None, None)
    assert_device(client, headers, device, "fault_reported", 2)

    close_early = transition(client, write_headers, "supervisor", order, "close", note="尚未维修")
    assert_error(close_early, 409, "invalid_transition")
    wrong_assignee = transition(
        client, write_headers, "supervisor", order, "assign", assignee_id=order["reporter_id"]
    )
    assert_error(wrong_assignee, 409, "invalid_assignee")

    technician = actor_id(client, headers, "tech")
    expected = [
        ("supervisor", "assign", {"assignee_id": technician}, "assigned", "fault_reported", 2),
        ("tech", "start", {}, "in_progress", "under_maintenance", 3),
        ("tech", "resolve", {"note": "已修复"}, "resolved", "under_maintenance", 3),
        ("supervisor", "reject_resolution", {"note": "需复查"}, "in_progress", "under_maintenance", 3),
        ("tech", "resolve", {"note": "已复查"}, "resolved", "under_maintenance", 3),
        ("supervisor", "close", {"note": "已验收"}, "closed", "operational", 4),
    ]
    old_in_progress = None
    for version, (username, action, fields, state, device_state, device_version) in enumerate(expected, 2):
        response = transition(client, write_headers, username, order, action, **fields)
        assert response.status_code == 200, response.text
        order = response.json()
        assert (order["status"], order["version"], order["assignee_id"]) == (state, version, technician)
        assert (order["ended_at"] is not None) == (state == "closed")
        assert_device(client, headers, device, device_state, device_version)
        if action == "start":
            old_in_progress = order
        if action == "reject_resolution":
            stale = transition(client, write_headers, "tech", old_in_progress, "resolve", note="旧版本请求")
            assert_error(stale, 409, "version_conflict")

    terminal = transition(client, write_headers, "supervisor", order, "cancel", note="已完成")
    assert_error(terminal, 409, "invalid_transition")
    response = client.get(f"{order_url}/logs", headers=headers["employee"])
    assert response.status_code == 200, response.text
    events = response.json()["items"]
    assert [event["action"] for event in events] == ["create", *(action for _, action, *_ in expected)]
    assert [event["order_version"] for event in events] == list(range(1, 8))
    assert events[0]["from_status"] is None and events[0]["to_status"] == "submitted"
    assert events[1]["from_assignee_id"] is None and events[1]["to_assignee_id"] == technician
    assert events[-1]["created_at"] == order["ended_at"] == order["updated_at"]

    next_order = create_order(client, write_headers, device)
    assert next_order["id"] != order["id"]
    assert_device(client, headers, device, "fault_reported", 5)


def test_cancellation_leaves_device_out_of_service(client, headers, write_headers):
    device = create_device(client, write_headers)
    order = create_order(client, write_headers, device)
    response = transition(client, write_headers, "employee", order, "cancel", note="需现场复核")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "cancelled"
    assert response.json()["ended_at"] is not None
    assert_device(client, headers, device, "out_of_service", 3)

    response = client.post(
        f"{API}/devices/{device['id']}/transitions",
        headers=write_headers("supervisor"),
        json={"action": "restore", "expected_version": 3},
    )
    assert response.status_code == 200, response.text
    assert_device(client, headers, device, "operational", 4)


def test_work_order_reference_checks_model_and_preserves_snapshot(client, headers, write_headers):
    device = create_device(client, write_headers)
    manual_body = {
        "id": "pump-manual", "title": "循环泵手册", "model": "P200", "version": "1",
        "url": "https://example.com/pump.pdf#old",
        "alarms": [{"code": "E-1", "summary": "启动异常", "keywords": [], "page": 2, "pdf_page": 5}],
    }

    def add_manual(body):
        response = client.post(f"{API}/manuals", headers=write_headers("supervisor"), json=body)
        assert response.status_code == 201, response.text
        response = client.post(
            f"{API}/manuals/{body['id']}/transitions",
            headers=write_headers("supervisor"),
            json={"action": "publish", "expected_status": "draft"},
        )
        assert response.status_code == 200, response.text

    add_manual(manual_body)
    body = {**order_body(device), "manual_id": manual_body["id"], "alarm_code": "ｅ-1"}
    response = client.post(f"{API}/work-orders", headers=write_headers("employee"), json=body)
    assert_error(response, 422, "manual_model_mismatch")
    assert_device(client, headers, device, "operational", 1)

    add_manual({**manual_body, "id": "pump-manual-p100", "model": device["model"]})
    body["manual_id"] = "pump-manual-p100"
    response = client.post(f"{API}/work-orders", headers=write_headers("employee"), json=body)
    assert response.status_code == 201, response.text
    order = response.json()
    assert order["alarm_code"] == "E-1"
    assert order["source"]["page"] == 2
    assert order["source"]["url"] == "https://example.com/pump.pdf#page=5"
    archived = client.post(
        f"{API}/manuals/{body['manual_id']}/transitions",
        headers=write_headers("supervisor"),
        json={"action": "archive", "expected_status": "published"},
    )
    assert archived.status_code == 200, archived.text
    response = client.get(f"{API}/work-orders/{order['id']}", headers=headers["employee"])
    assert response.status_code == 200, response.text
    assert response.json()["source"] == order["source"]


@pytest.mark.parametrize("same_key", [False, True])
def test_concurrent_creation_has_one_order_and_log(client, headers, write_headers, same_key):
    device = create_device(client, write_headers)
    body = order_body(device)
    keys = ["concurrent-create-01", "concurrent-create-01" if same_key else "concurrent-create-02"]
    responses = race(*(
        lambda key=key: client.post(f"{API}/work-orders", headers=write_headers("employee", key), json=body)
        for key in keys
    ))
    success = next(response for response in responses if response.status_code == 201)
    if same_key:
        assert [response.status_code for response in responses] == [201, 201]
        assert responses[0].content == responses[1].content
        assert responses[0].headers["Location"] == responses[1].headers["Location"]
        assert sorted(response.headers.get("Idempotency-Replayed", "") for response in responses) == ["", "true"]
    else:
        assert sorted(response.status_code for response in responses) == [201, 409]
        failed = next(response for response in responses if response.status_code == 409)
        assert_error(failed, 409, "active_work_order_exists")

    order = success.json()
    response = client.get(f"{API}/work-orders", headers=headers["supervisor"])
    assert response.json()["total"] == 1
    response = client.get(f"{API}/work-orders/{order['id']}/logs", headers=headers["supervisor"])
    assert response.json()["total"] == 1
    assert_device(client, headers, device, "fault_reported", 2)


def test_create_replay_returns_original_bytes_and_key_is_actor_scoped(client, headers, write_headers):
    device = create_device(client, write_headers)
    key = "one-create-snapshot"
    body = order_body(device)
    sent = client.post(f"{API}/work-orders", headers=write_headers("employee", key), json=body)
    assert sent.status_code == 201, sent.text
    order = sent.json()
    assigned = transition(
        client, write_headers, "supervisor", order, "assign", assignee_id=actor_id(client, headers, "tech")
    )
    assert assigned.status_code == 200, assigned.text

    replay = client.post(
        f"{API}/work-orders", headers=write_headers("employee", key),
        json={**body, "manual_id": None, "alarm_code": None},
    )
    assert (replay.status_code, replay.content) == (201, sent.content)
    assert replay.headers["Location"] == sent.headers["Location"]
    assert replay.headers["Idempotency-Replayed"] == "true"

    conflict = client.post(
        f"{API}/work-orders", headers=write_headers("employee", key), json={**body, "title": "新标题"}
    )
    assert_error(conflict, 409, "idempotency_key_conflict")
    other_actor = client.post(f"{API}/work-orders", headers=write_headers("employee2", key), json=body)
    assert_error(other_actor, 409, "active_work_order_exists")


def test_retire_and_report_cannot_both_commit(client, headers, write_headers):
    device = create_device(client, write_headers)
    reported, retired = race(
        lambda: client.post(f"{API}/work-orders", headers=write_headers("supervisor"), json=order_body(device)),
        lambda: client.post(
            f"{API}/devices/{device['id']}/transitions",
            headers=write_headers("supervisor"),
            json={"action": "retire", "expected_version": device["version"]},
        ),
    )
    if reported.status_code == 201:
        assert_error(retired, 409, "active_work_order_exists")
        assert_device(client, headers, device, "fault_reported", 2)
    else:
        assert retired.status_code == 200, retired.text
        assert_error(reported, 409, "device_retired")
        assert_device(client, headers, device, "retired", 2)


def test_failed_log_write_rolls_back_order_device_and_key(client, headers, write_headers, db_url, monkeypatch):
    device = create_device(client, write_headers)
    key = "rollback-order-key"
    body = order_body(device)

    def fail_log(*args, **kwargs):
        raise ApiError(500, "internal_error", "服务内部错误")

    with monkeypatch.context() as patch:
        patch.setattr(orders, "_append_log", fail_log)
        failed = client.post(f"{API}/work-orders", headers=write_headers("employee", key), json=body)
    assert_error(failed, 500, "internal_error")
    assert_device(client, headers, device, "operational", 1)
    with connect(db_url) as conn:
        assert conn.execute("SELECT count(*) AS total FROM work_orders").fetchone()["total"] == 0
        assert conn.execute("SELECT count(*) AS total FROM work_order_logs").fetchone()["total"] == 0
        assert conn.execute(
            "SELECT count(*) AS total FROM idempotency_records WHERE key = %s", (key,)
        ).fetchone()["total"] == 0

    retried = client.post(f"{API}/work-orders", headers=write_headers("employee", key), json=body)
    assert retried.status_code == 201, retried.text
    assert "Idempotency-Replayed" not in retried.headers


def test_reassign_hides_order_logs_and_old_idempotent_response(client, headers, write_headers):
    device = create_device(client, write_headers)
    order = create_order(client, write_headers, device)
    order_url = f"{API}/work-orders/{order['id']}"
    employee2 = headers["employee2"]
    assert_error(client.get(order_url, headers=employee2), 404, "not_found")
    assert_error(client.get(f"{order_url}/logs", headers=employee2), 404, "not_found")
    assert_error(transition(client, write_headers, "employee2", order, "cancel", note="试图撤销"), 404, "not_found")
    hidden_filter = client.get(f"{API}/work-orders", headers=employee2, params={"reporter_id": order["reporter_id"]})
    assert_error(hidden_filter, 403, "forbidden")
    assert client.get(f"{API}/work-orders", headers=employee2).json()["total"] == 0

    assigned = transition(
        client, write_headers, "supervisor", order, "assign", assignee_id=actor_id(client, headers, "tech")
    )
    assert assigned.status_code == 200, assigned.text
    key = "technician-start-key"
    started = transition(client, write_headers, "tech", assigned.json(), "start", key=key)
    assert started.status_code == 200, started.text
    moved = transition(
        client, write_headers, "supervisor", started.json(), "reassign",
        assignee_id=actor_id(client, headers, "tech2"), note="交接维修",
    )
    assert moved.status_code == 200, moved.text
    assert_device(client, headers, device, "under_maintenance", 3)

    assert_error(client.get(order_url, headers=headers["tech"]), 404, "not_found")
    assert_error(client.get(f"{order_url}/logs", headers=headers["tech"]), 404, "not_found")
    assert_error(transition(client, write_headers, "tech", assigned.json(), "start", key=key), 404, "not_found")
    assert_error(transition(client, write_headers, "tech", moved.json(), "resolve", note="旧维修员"), 404, "not_found")
    assert client.get(f"{API}/work-orders", headers=headers["tech"]).json()["total"] == 0

    history = client.get(f"{order_url}/logs", headers=headers["tech2"], params={"page": 2, "page_size": 2})
    assert history.status_code == 200, history.text
    assert history.json()["total"] == 4
    start, reassign = history.json()["items"]
    assert (start["action"], reassign["action"]) == ("start", "reassign")
    assert start["to_assignee_id"] == reassign["from_assignee_id"]
    assert reassign["to_assignee_id"] == moved.json()["assignee_id"]


def test_reassign_racing_start_rechecks_scope_and_version(client, headers, write_headers):
    device = create_device(client, write_headers)
    order = create_order(client, write_headers, device)
    tech = actor_id(client, headers, "tech")
    tech2 = actor_id(client, headers, "tech2")
    assigned = transition(client, write_headers, "supervisor", order, "assign", assignee_id=tech)
    assert assigned.status_code == 200, assigned.text
    assigned_order = assigned.json()

    started, reassigned = race(
        lambda: transition(client, write_headers, "tech", assigned_order, "start"),
        lambda: transition(
            client, write_headers, "supervisor", assigned_order, "reassign",
            assignee_id=tech2, note="交接维修",
        ),
    )
    if reassigned.status_code == 200:
        assert_error(started, 404, "not_found")
        assert reassigned.json()["assignee_id"] == tech2
        assert_device(client, headers, device, "fault_reported", 2)
    else:
        assert started.status_code == 200, started.text
        assert_error(reassigned, 409, "version_conflict")
        assert started.json()["assignee_id"] == tech
        assert_device(client, headers, device, "under_maintenance", 3)

    history = client.get(f"{API}/work-orders/{order['id']}/logs", headers=headers["supervisor"])
    assert history.status_code == 200, history.text
    assert history.json()["total"] == 3
