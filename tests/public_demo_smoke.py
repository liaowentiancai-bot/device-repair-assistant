"""Run the complete offline demo against an isolated, seeded local instance."""

import argparse
import json
import os
from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import urlencode, urlsplit
from uuid import uuid4


API = "/api/v1"
MANUAL = "atv320-v06"
ALARM = "OCF"
SOURCE_PAGE = 413


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class LocalAPI:
    def __init__(self, base_url):
        url = urlsplit(base_url)
        require(
            url.scheme in {"http", "https"}
            and url.hostname in {"127.0.0.1", "localhost", "::1"}
            and not (url.username or url.password or url.query or url.fragment)
            and url.path in {"", "/"},
            "Use the base URL of an isolated local demo instance.",
        )
        self.address = (url.hostname, url.port)
        self.connection = HTTPSConnection if url.scheme == "https" else HTTPConnection

    def request(self, method, path, token=None, *, status=200, payload=None, key=None, stream=False):
        headers = {"Accept": "text/event-stream" if stream else "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if key:
            headers["Idempotency-Key"] = key
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        with closing(self.connection(*self.address, timeout=30)) as connection:
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            raw = response.read()
            require(response.status == status, f"{method} {path}: expected HTTP {status}, got {response.status}")
        content = raw.decode("utf-8") if stream else json.loads(raw)
        return content, response.headers

    def get(self, path, token=None):
        return self.request("GET", path, token)[0]

    def post(self, path, payload, token=None, **options):
        return self.request("POST", path, token, payload=payload, **options)

    def login(self, role, username, password):
        result, _ = self.post(f"{API}/auth/login", {"username": username, "password": password})
        token = result["access_token"]
        user = self.get(f"{API}/me", token)
        require(user["role"] == role and user["username"] == username, f"Unexpected {role} account.")
        return token, user["id"]


def parse_events(stream):
    events = {}
    for frame in stream.replace("\r\n", "\n").split("\n\n"):
        lines = frame.splitlines()
        event = next((line[6:].strip() for line in lines if line.startswith("event:")), None)
        payload = "\n".join(line[5:].lstrip(" ") for line in lines if line.startswith("data:"))
        if event and payload:
            events[event] = json.loads(payload)
    return events


def check_source(source):
    require(
        source["model"] == "ATV320" and source["page"] == SOURCE_PAGE
        and source["url"].endswith(f"#page={SOURCE_PAGE}"),
        "Expected the ATV320 manual citation and PDF page 413.",
    )


def run(base_url, asset_code):
    credentials = {}
    for role in ("employee", "supervisor", "technician"):
        prefix = f"REPAIR_SMOKE_{role.upper()}"
        password = os.environ.get(f"{prefix}_PASSWORD")
        require(password, f"Set {prefix}_PASSWORD before running the smoke test.")
        credentials[role] = (os.environ.get(f"{prefix}_USERNAME", role), password)

    client = LocalAPI(base_url)
    client.get("/health/ready")
    employee, _ = client.login("employee", *credentials["employee"])
    supervisor, _ = client.login("supervisor", *credentials["supervisor"])
    technician, technician_id = client.login("technician", *credentials["technician"])

    devices = client.get(f"{API}/devices?{urlencode({'asset_code': asset_code})}", supervisor)["items"]
    require(len(devices) == 1, f"Seed one ATV320 device with asset code {asset_code} in the demo database.")
    device = devices[0]
    require(device["model"] == "ATV320" and device["status"] == "operational", "Demo device must be an operational ATV320.")
    device_id = device["id"]
    device_path = f"{API}/devices/{device_id}"
    list_path = f"{API}/work-orders?{urlencode({'device_id': device_id})}"
    order_count = client.get(list_path, supervisor)["total"]

    search, _ = client.post(f"{API}/search", {"manual_id": MANUAL, "alarm_code": ALARM}, employee)
    require(search["mode"] == "exact" and len(search["matches"]) == 1, "Expected one exact OCF match.")
    require(search["matches"][0]["code"] == ALARM, "The lookup returned another alarm code.")
    check_source(search["matches"][0]["source"])

    thread, _ = client.post(f"{API}/agent/threads", {"device_id": device_id}, employee, status=201)
    require(thread["device_id"] == device_id and thread["manual_id"] == MANUAL, "The thread selected a different device or manual.")
    thread_path = f"{API}/agent/threads/{thread['id']}"
    stream, _ = client.post(
        f"{thread_path}/turns/stream",
        {"query": f"现场显示 {ALARM}，一启动就停机，帮我报修", "expected_version": thread["version"]},
        employee,
        stream=True,
    )
    events = parse_events(stream)
    require(events.get("done", {}).get("ok") is True, "The Agent did not finish successfully.")
    final = events["final"]
    pending = final["thread"]["pending_draft"]
    require(pending and pending["status"] == "pending", "No pending work-order draft was produced.")
    require(final["repair"]["action"] == "report", "The Agent did not route the request to reporting.")
    check_source(final["draft"]["source"])
    current = client.get(device_path, supervisor)
    require((current["status"], current["version"]) == (device["status"], device["version"]), "Draft changed device state before confirmation.")
    require(client.get(list_path, supervisor)["total"] == order_count, "Draft created an order before confirmation.")

    confirmation = {"device_id": device_id, "draft_id": pending["id"], "expected_version": final["thread"]["version"]}
    key = uuid4().hex
    created, first_headers = client.post(f"{thread_path}/confirm", confirmation, employee, status=201, key=key)
    replayed, replay_headers = client.post(f"{thread_path}/confirm", confirmation, employee, status=201, key=key)
    order = created["work_order"]
    require(first_headers.get("Location") and first_headers["Location"] == replay_headers["Location"], "Confirmation replay changed its Location.")
    require(replayed == created and replay_headers.get("Idempotency-Replayed") == "true", "Confirmation was not idempotent.")
    require(client.get(list_path, supervisor)["total"] == order_count + 1, "Confirmation did not create exactly one order.")
    require(order["status"] == "submitted" and order["device_id"] == device_id, "The new order is not submitted for the demo device.")
    require(client.get(device_path, supervisor)["status"] == "fault_reported", "The device did not enter fault_reported.")
    check_source(order["source"])

    order_path = f"{API}/work-orders/{order['id']}"
    for action, actor, fields, order_status, device_status in (
        ("assign", supervisor, {"assignee_id": technician_id}, "assigned", "fault_reported"),
        ("start", technician, {}, "in_progress", "under_maintenance"),
        ("resolve", technician, {"note": "演示验收：检修完成"}, "resolved", "under_maintenance"),
        ("close", supervisor, {"note": "演示验收：复核已通过"}, "closed", "operational"),
    ):
        order, _ = client.post(
            f"{order_path}/transitions", {"action": action, "expected_version": order["version"], **fields},
            actor, key=uuid4().hex,
        )
        require(order["status"] == order_status, f"Unexpected work-order state after {action}.")
        require(client.get(device_path, supervisor)["status"] == device_status, f"Unexpected device state after {action}.")

    logs = client.get(f"{order_path}/logs", supervisor)["items"]
    require([log["action"] for log in logs] == ["create", "assign", "start", "resolve", "close"], "Incorrect work-order audit trail.")
    print(f"PASS: OCF source page {SOURCE_PAGE}, draft left state unchanged, replay created one order, device restored to operational.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:18010")
    parser.add_argument("--asset-code", default="DEMO-ATV320", help="Asset code for a dedicated ATV320 demo device")
    args = parser.parse_args()
    try:
        run(args.base_url, args.asset_code)
    except (HTTPException, OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"FAIL: {error}\n")


if __name__ == "__main__":
    main()
