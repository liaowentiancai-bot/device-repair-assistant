from hashlib import sha256

import pytest

import answering
import pdf_library
from database import connect


API = "/api/v1"
IMPORT = f"{API}/manuals/import"
PDF = b"%PDF-1.7\nimport fixture\n%%EOF\n"
MANUAL = {
    "manual_id": "atv320-pdf",
    "title": "ATV320 测试手册",
    "model": " atv320 ",
    "version": "11",
    "start_page": "2",
    "end_page": "4",
    "original_url": "https://example.com/vendor/atv320.pdf",
}
ALARM = {
    "code": "OCF",
    "summary": "过电流。请检查是否有机械卡滞。",
    "keywords": ["电机电流过大", "过电流"],
    "page": 5,
    "pdf_page": 3,
    "excerpt": "Overcurrent",
}


@pytest.fixture
def extraction_calls(monkeypatch):
    calls = []

    def extract(pdf, first, last):
        calls.append((pdf, first, last))
        return [ALARM.copy()]

    monkeypatch.setattr(pdf_library, "extract_manual", extract)
    return calls


def _upload(client, headers, *, pdf=PDF, **fields):
    return client.post(
        IMPORT, headers=headers,
        data={**MANUAL, **fields},
        files={"file": ("fixture.pdf", pdf, "application/pdf")},
    )


def _set_status(client, write_headers, manual_id, action, expected_status):
    response = client.post(
        f"{API}/manuals/{manual_id}/transitions", headers=write_headers(),
        json={"action": action, "expected_status": expected_status},
    )
    assert response.status_code == 200, response.text


def _assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


def test_pdf_import_replays_the_same_response_and_preserves_original_bytes(
    client, headers, write_headers, db_url, extraction_calls,
):
    request_headers = write_headers(key="module2-import-replay-01")
    first = _upload(client, request_headers)
    assert first.status_code == 201, first.text
    manual_id = MANUAL["manual_id"]
    manual_path = f"{API}/manuals/{manual_id}"
    assert first.headers["Location"] == manual_path
    result = first.json()
    assert result["manual"]["id"] == manual_id
    assert result["manual"]["model"] == "ATV320"
    assert result["manual"]["status"] == "draft"
    assert result["manual"]["url"] == f"{manual_path}/pdf"
    assert (result["entries"], result["sha256"], result["start_page"], result["end_page"]) == (
        1, sha256(PDF).hexdigest(), 2, 4,
    )

    replay = _upload(client, request_headers)
    assert (replay.status_code, replay.content) == (first.status_code, first.content)
    assert replay.headers["Location"] == first.headers["Location"]
    assert replay.headers["Idempotency-Replayed"] == "true"
    _assert_error(_upload(client, request_headers, pdf=PDF + b"different"), 409, "idempotency_key_conflict")
    assert extraction_calls == [(PDF, 2, 4)]

    original = client.get(f"{manual_path}/pdf", headers=headers["supervisor"])
    assert original.status_code == 200, original.text
    assert original.content == PDF
    assert original.headers["Content-Type"] == "application/pdf"
    assert original.headers["Content-Disposition"] == f'inline; filename="{manual_id}.pdf"'
    with connect(db_url) as connection:
        assert connection.execute(
            "SELECT pdf, original_url FROM manual_pdfs WHERE manual_id = %s", (manual_id,),
        ).fetchone() == {"pdf": PDF, "original_url": MANUAL["original_url"]}


def test_duplicate_pdf_rolls_back_new_metadata_and_idempotency_key(
    client, write_headers, db_url, extraction_calls,
):
    first = _upload(client, write_headers())
    assert first.status_code == 201, first.text
    second_id = "atv320-second"
    key = "module2-duplicate-retry-01"
    request_headers = write_headers(key=key)
    rejected = _upload(client, request_headers, manual_id=second_id)
    _assert_error(rejected, 409, "duplicate_manual_pdf")

    with connect(db_url) as connection:
        assert connection.execute("SELECT id FROM manuals ORDER BY id").fetchall() == [{"id": MANUAL["manual_id"]}]
        assert connection.execute("SELECT count(*) AS count FROM manual_pdfs").fetchone() == {"count": 1}
        assert connection.execute("SELECT key FROM idempotency_records WHERE key = %s", (key,)).fetchone() is None

    recovered = _upload(client, request_headers, manual_id=second_id, pdf=PDF + b"second PDF")
    assert recovered.status_code == 201, recovered.text
    assert recovered.json()["manual"]["id"] == second_id
    assert recovered.headers.get("Idempotency-Replayed") is None


def test_pdf_access_uses_publication_and_current_order_assignment(client, headers, write_headers, extraction_calls):
    imported = _upload(client, write_headers())
    assert imported.status_code == 201, imported.text
    manual_id = MANUAL["manual_id"]
    pdf_path = f"{API}/manuals/{manual_id}/pdf"
    _assert_error(client.get(pdf_path), 401, "authentication_required")
    _assert_error(client.get(pdf_path, headers=headers["employee"]), 404, "not_found")
    assert client.get(pdf_path, headers=headers["supervisor"]).content == PDF

    _set_status(client, write_headers, manual_id, "publish", "draft")
    assert client.get(pdf_path, headers=headers["employee2"]).content == PDF
    device = client.post(
        f"{API}/devices", headers=write_headers(),
        json={"asset_code": "MODULE2-DEV", "name": "变频器", "model": "ATV320", "location": "车间"},
    )
    assert device.status_code == 201, device.text
    created = client.post(
        f"{API}/work-orders", headers=write_headers("employee"),
        json={
            "device_id": device.json()["id"], "title": "变频器报警", "observation": "电机电流过大",
            "description": "请核对过电流", "manual_id": manual_id, "alarm_code": ALARM["code"],
        },
    )
    assert created.status_code == 201, created.text
    order = created.json()
    assert order["source"]["url"] == f"{pdf_path}#page=3"
    order_actions = f"{API}/work-orders/{order['id']}/transitions"
    tech = client.get(f"{API}/me", headers=headers["tech"]).json()["id"]
    assigned = client.post(
        order_actions, headers=write_headers(),
        json={"action": "assign", "assignee_id": tech, "expected_version": order["version"]},
    )
    assert assigned.status_code == 200, assigned.text
    _set_status(client, write_headers, manual_id, "archive", "published")

    for user in ("supervisor", "employee", "tech"):
        response = client.get(pdf_path, headers=headers[user])
        assert (response.status_code, response.content) == (200, PDF)
    for user in ("employee2", "tech2"):
        _assert_error(client.get(pdf_path, headers=headers[user]), 404, "not_found")

    tech2 = client.get(f"{API}/me", headers=headers["tech2"]).json()["id"]
    reassigned = client.post(
        order_actions, headers=write_headers(),
        json={
            "action": "reassign", "assignee_id": tech2, "expected_version": assigned.json()["version"],
            "note": "值班调整",
        },
    )
    assert reassigned.status_code == 200, reassigned.text
    _assert_error(client.get(pdf_path, headers=headers["tech"]), 404, "not_found")
    assert client.get(pdf_path, headers=headers["tech2"]).content == PDF


def test_pdf_import_validates_identity_role_and_request_before_extraction(
    client, headers, write_headers, extraction_calls,
):
    _assert_error(_upload(client, {}), 401, "authentication_required")
    _assert_error(_upload(client, write_headers("employee")), 403, "forbidden")
    _assert_error(_upload(client, headers["supervisor"]), 400, "idempotency_key_required")
    wrong_type = client.post(IMPORT, headers=write_headers(), json=MANUAL)
    _assert_error(wrong_type, 415, "invalid_content_type")
    _assert_error(_upload(client, write_headers(), end_page="42"), 422, "validation_error")
    _assert_error(_upload(client, write_headers(), original_url="https://user@example.com/guide.pdf"), 422, "validation_error")
    _assert_error(_upload(client, write_headers(), unknown="unexpected"), 422, "validation_error")
    assert extraction_calls == []


def test_ask_requires_a_published_manual_and_uses_verified_citations(
    client, headers, write_headers, extraction_calls, monkeypatch,
):
    def model_reply(self, question, matches):
        assert matches[0].code == ALARM["code"]
        return answering.ModelReply(answerable=True, answer="手册指出这是过电流报警。", citations=[{"id": 1, "span": 1}])

    monkeypatch.setattr(answering.Ollama, "ask", model_reply)
    imported = _upload(client, write_headers())
    assert imported.status_code == 201, imported.text
    manual_id = MANUAL["manual_id"]
    question = {"manual_id": manual_id, "question": "电机电流过大怎么办？"}
    _assert_error(client.post(f"{API}/ask", json=question), 401, "authentication_required")
    _assert_error(client.post(f"{API}/ask", headers=headers["supervisor"], json=question), 404, "not_found")

    _set_status(client, write_headers, manual_id, "publish", "draft")
    response = client.post(f"{API}/ask", headers=headers["employee"], json=question)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "answered"
    assert result["quotes"] == [ALARM["excerpt"]]
    assert result["sources"][0]["source"]["url"] == f"{API}/manuals/{manual_id}/pdf#page=3"
    exact = client.post(f"{API}/ask", headers=headers["employee"], json={**question, "question": "OCF"})
    assert exact.status_code == 200, exact.text
    assert exact.json()["status"] == "exact"
    _assert_error(
        client.post(f"{API}/ask", headers=headers["employee"], json={**question, "question": " "}),
        422, "validation_error",
    )

    _set_status(client, write_headers, manual_id, "archive", "published")
    _assert_error(client.post(f"{API}/ask", headers=headers["supervisor"], json=question), 404, "not_found")
