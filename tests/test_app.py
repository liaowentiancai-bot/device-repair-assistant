import json
from pathlib import Path

import pytest


API = "/api/v1"


@pytest.fixture
def catalog_entries():
    return [
        {
            "id": "unit-a-v1",
            "title": "A 型设备手册",
            "model": "Unit A",
            "version": "1",
            "url": "https://example.com/unit-a-v1.pdf#old",
            "alarms": [
                {
                    "code": "E-42",
                    "summary": "轴承振动超过阈值",
                    "keywords": ["轴承振动", "异常振动"],
                    "page": 17,
                    "pdf_page": 21,
                }
            ],
        },
        {
            "id": "unit-a-v2",
            "title": "A 型设备手册",
            "model": "Unit A",
            "version": "2",
            "url": "https://example.com/unit-a-v2.pdf",
            "alarms": [
                {
                    "code": "E-42",
                    "summary": "输入电压波动",
                    "keywords": ["输入电压"],
                    "page": 31,
                }
            ],
        },
        {
            "id": "unit-b-v1",
            "title": "B 型设备手册",
            "model": "Unit B",
            "version": "1",
            "url": "https://example.com/unit-b-v1.pdf",
            "alarms": [
                {
                    "code": "E-99",
                    "summary": "传感器连接异常",
                    "keywords": ["传感器"],
                    "page": 8,
                }
            ],
        },
    ]


def _publish(client, write_headers, payload):
    created = client.post(f"{API}/manuals", headers=write_headers(), json=payload)
    assert created.status_code == 201, created.text
    published = client.post(
        f"{API}/manuals/{payload['id']}/transitions",
        headers=write_headers(),
        json={"expected_status": "draft", "action": "publish"},
    )
    assert published.status_code == 200, published.text


@pytest.fixture
def published_catalog(client, catalog_entries, write_headers):
    for payload in catalog_entries:
        _publish(client, write_headers, payload)


def test_ui_entry_page_serves_stylesheet_and_javascript(client):
    page = client.get("/")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")

    for asset, mime in (("/static/styles.css", "text/css"), ("/static/app.js", "javascript")):
        assert asset in page.text
        response = client.get(asset)
        assert response.status_code == 200
        assert mime in response.headers["content-type"]
        assert response.content


@pytest.mark.parametrize(
    ("manual_id", "version", "page", "pdf_page", "summary"),
    [
        ("unit-a-v1", "1", 17, 21, "轴承振动超过阈值"),
        ("unit-a-v2", "2", 31, 31, "输入电压波动"),
    ],
)
def test_exact_search_respects_manual_version(
    client, headers, published_catalog, manual_id, version, page, pdf_page, summary,
):
    response = client.post(
        f"{API}/search",
        headers=headers["employee"],
        json={"manual_id": manual_id, "alarm_code": "  ｅ－４２  ", "description": "无关描述"},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["mode"] == "exact"
    match, = result["matches"]
    assert match["code"] == "E-42"
    assert match["summary"] == summary
    assert match["source"] == {
        "title": "A 型设备手册",
        "model": "UNIT A",
        "version": version,
        "page": page,
        "url": f"https://example.com/{manual_id}.pdf#page={pdf_page}",
        "excerpt": None,
    }


@pytest.mark.parametrize(
    ("manual_id", "alarm_code"), [("unit-a-v1", "E-123"), ("unit-b-v1", "E-42")],
)
def test_exact_search_stays_in_requested_manual(client, headers, published_catalog, manual_id, alarm_code):
    response = client.post(
        f"{API}/search",
        headers=headers["employee"],
        json={"manual_id": manual_id, "alarm_code": alarm_code, "description": "传感器"},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"mode": "exact", "matches": []}


@pytest.mark.parametrize(
    ("description", "expected_codes"),
    [
        ("运行时出现异常振动", ["E-42"]),
        ("门禁读卡", []),
        ("监控显示 Ｅ－４２", ["E-42"]),
        ("监控显示 E-99，并出现异常振动", []),
    ],
)
def test_description_search_returns_cited_matches(client, headers, published_catalog, description, expected_codes):
    response = client.post(
        f"{API}/search",
        headers=headers["employee"],
        json={"manual_id": "unit-a-v1", "description": description},
    )
    assert response.status_code == 200, response.text
    assert response.json()["mode"] == "description"
    assert [match["code"] for match in response.json()["matches"]] == expected_codes


def test_original_manuals_preserve_same_code_distinct_sources(client, headers, write_headers):
    catalog = Path(__file__).resolve().parents[1] / "data" / "manuals.json"
    for payload in json.loads(catalog.read_text(encoding="utf-8")):
        _publish(client, write_headers, payload)

    for manual_id, model, page, excerpt, other_code in (
        ("atv320-v06", "ATV320", 412, "DC Bus Overvoltage", "SPIF"),
        ("atv12-2018", "ATV12", 110, "Overbraking", "LFF3"),
    ):
        response = client.post(
            f"{API}/search",
            headers=headers["employee"],
            json={"manual_id": manual_id, "alarm_code": "OBF"},
        )
        assert response.status_code == 200, response.text
        match, = response.json()["matches"]
        assert match["source"]["model"] == model
        assert match["source"]["page"] == page
        assert match["source"]["excerpt"] == excerpt
        assert match["source"]["url"].endswith(f"#page={page}")

        response = client.post(
            f"{API}/search",
            headers=headers["employee"],
            json={"manual_id": manual_id, "alarm_code": other_code},
        )
        assert response.status_code == 200, response.text
        assert response.json()["matches"] == []


def test_draft_is_read_only_and_carries_precise_source(client, headers, published_catalog):
    input_body = {
        "manual_id": "unit-a-v1",
        "alarm_code": "E-42",
        "observation": "开机五分钟后出现振动，已记录现场现象。",
    }
    response = client.post(f"{API}/drafts", headers=headers["employee"], json=input_body)
    assert response.status_code == 200, response.text
    draft = response.json()
    assert input_body.items() <= draft.items()
    assert draft["generation"] == "template"
    assert draft["title"].strip()
    assert draft["description"].strip()
    assert draft["source"]["page"] == 17
    assert draft["source"]["url"].endswith("#page=21")
    assert client.get(f"{API}/work-orders", headers=headers["supervisor"]).json()["total"] == 0


def test_draft_retains_reference_within_confirmation_limits(client, headers, write_headers, catalog_entries):
    payload = catalog_entries[0]
    payload["alarms"][0]["summary"] = "故" * 2000
    _publish(client, write_headers, payload)
    response = client.post(
        f"{API}/drafts",
        headers=headers["employee"],
        json={"manual_id": payload["id"], "alarm_code": "E-42", "observation": "振" * 1000},
    )
    assert response.status_code == 200, response.text
    draft = response.json()
    assert len(draft["title"]) <= 120
    assert len(draft["description"]) <= 2000
    assert draft["description"].endswith("实际故障原因待维修人员核实。")


@pytest.mark.parametrize(
    ("route", "body", "status", "code"),
    [
        ("search", {"manual_id": "missing", "alarm_code": "E-42"}, 404, "not_found"),
        ("search", {"manual_id": "unit-a-v1"}, 422, "validation_error"),
        ("drafts", {"manual_id": "unit-a-v1", "alarm_code": "E-42"}, 422, "validation_error"),
        (
            "drafts",
            {"manual_id": "unit-b-v1", "alarm_code": "E-42", "observation": "现场发现异常。"},
            404,
            "alarm_not_found",
        ),
    ],
)
def test_search_and_draft_reject_invalid_intents(client, headers, published_catalog, route, body, status, code):
    response = client.post(f"{API}/{route}", headers=headers["employee"], json=body)
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


def test_manual_catalog_visibility_and_lifecycle(client, headers, write_headers, catalog_entries):
    payload = catalog_entries[0]
    path = f"{API}/manuals/{payload['id']}"
    denied = client.post(f"{API}/manuals", headers=write_headers("employee"), json=payload)
    assert denied.status_code == 403
    created = client.post(f"{API}/manuals", headers=write_headers(), json=payload)
    assert created.status_code == 201, created.text
    assert created.headers["Location"] == path
    assert created.json()["status"] == "draft"
    assert "alarms" not in created.json()

    duplicate = client.post(f"{API}/manuals", headers=write_headers(), json=payload)
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "manual_id_conflict"
    assert client.get(path, headers=headers["employee"]).status_code == 404
    assert client.get(path, headers=headers["supervisor"]).json()["alarms"][0]["pdf_page"] == 21
    for username in ("employee", "supervisor"):
        response = client.post(
            f"{API}/search", headers=headers[username], json={"manual_id": payload["id"], "alarm_code": "E-42"},
        )
        assert response.status_code == 404

    publish_key = write_headers()
    publish = {"expected_status": "draft", "action": "publish"}
    published = client.post(f"{path}/transitions", headers=publish_key, json=publish)
    assert published.status_code == 200, published.text
    assert published.json()["status"] == "published"
    assert client.get(path, headers=headers["tech"]).status_code == 200

    stale = client.post(f"{path}/transitions", headers=write_headers(), json=publish)
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "version_conflict"
    archive = {"expected_status": "published", "action": "archive"}
    archived = client.post(f"{path}/transitions", headers=write_headers(), json=archive)
    assert archived.status_code == 200, archived.text
    assert archived.json()["status"] == "archived"
    assert client.get(path, headers=headers["employee"]).status_code == 404

    replay = client.post(f"{path}/transitions", headers=publish_key, json=publish)
    assert replay.status_code == 200
    assert replay.content == published.content
    assert replay.headers["Idempotency-Replayed"] == "true"
    items = client.get(
        f"{API}/manuals", headers=headers["supervisor"], params={"status": "archived", "page_size": 1},
    ).json()
    assert items["total"] == 1
    assert items["items"] == [archived.json()]


def test_manual_alarm_registration_validates_canonical_uniqueness(client, write_headers, catalog_entries):
    payload = catalog_entries[0]
    payload["alarms"].append({**payload["alarms"][0], "code": " ｅ－４２ "})
    response = client.post(f"{API}/manuals", headers=write_headers(), json=payload)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"


def test_device_registration_edit_and_retirement(client, headers, write_headers):
    payload = {"asset_code": " ａｓｓｅｔ－０１ ", "name": "测试机台", "model": "unit a", "location": "产线 A"}
    denied = client.post(f"{API}/devices", headers=write_headers("tech"), json=payload)
    assert denied.status_code == 403
    response = client.post(f"{API}/devices", headers=write_headers(), json=payload)
    assert response.status_code == 201, response.text
    device = response.json()
    assert device["id"].isdecimal()
    assert device["asset_code"] == "ASSET-01"
    assert device["model"] == "UNIT A"
    assert device["version"] == 1
    assert device["status"] == "operational"
    path = f"{API}/devices/{device['id']}"
    assert response.headers["Location"] == path
    assert client.get(path, headers=headers["employee"]).json() == device

    duplicate = client.post(f"{API}/devices", headers=write_headers(), json=payload)
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "asset_code_conflict"
    unchanged = client.patch(
        path, headers=write_headers(), json={"expected_version": 1, "name": payload["name"]},
    )
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json() == device
    changed = client.patch(path, headers=write_headers(), json={"expected_version": 1, "location": "产线 B"})
    assert changed.status_code == 200, changed.text
    assert changed.json()["version"] == 2
    assert changed.json()["location"] == "产线 B"

    def transition(action, version):
        return client.post(
            f"{path}/transitions", headers=write_headers(), json={"action": action, "expected_version": version},
        )

    stale = transition("retire", 1)
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "version_conflict"
    invalid = transition("restore", 2)
    assert invalid.status_code == 409
    assert invalid.json()["error"]["code"] == "invalid_transition"
    stopped = transition("take_out_of_service", 2)
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["status"] == "out_of_service"
    restored = transition("restore", 3)
    assert restored.status_code == 200, restored.text
    assert restored.json()["status"] == "operational"
    retired = transition("retire", 4)
    assert retired.status_code == 200, retired.text
    assert retired.json()["status"] == "retired"
    assert retired.json()["version"] == 5

    assert client.get(path, headers=headers["employee"]).status_code == 404
    assert client.get(path, headers=headers["supervisor"]).json() == retired.json()
    retired_edit = client.patch(path, headers=write_headers(), json={"expected_version": 5, "name": "修订"})
    assert retired_edit.status_code == 409
    assert retired_edit.json()["error"]["code"] == "device_retired"
    employee_list = client.get(f"{API}/devices", headers=headers["employee"], params={"status": "retired"})
    assert employee_list.json()["total"] == 0
    supervisor_list = client.get(
        f"{API}/devices", headers=headers["supervisor"], params={"asset_code": "asset-01", "page": 2, "page_size": 1},
    )
    assert supervisor_list.json() == {"items": [], "page": 2, "page_size": 1, "total": 1}
