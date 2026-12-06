from datetime import UTC, datetime, timedelta

import jwt
from fastapi.testclient import TestClient

from app import create_app
from database import connect
from security import AUDIENCE, ISSUER

from conftest import TEST_PASSWORD, TEST_SECRET


PREFIX = "/api/v1"


def test_login_user_and_legacy_routes(client):
    missing = client.get(f"{PREFIX}/me")
    assert missing.status_code == 401
    assert missing.headers["WWW-Authenticate"] == "Bearer"
    assert missing.json()["error"]["code"] == "authentication_required"
    for username in ("employee", "missing"):
        failed = client.post(f"{PREFIX}/auth/login", json={"username": username, "password": "invalid"})
        assert failed.status_code == 401
        assert failed.json()["error"]["code"] == "invalid_credentials"
    login = client.post(f"{PREFIX}/auth/login", json={"username": "  EMPLOYEE ", "password": TEST_PASSWORD})
    assert login.status_code == 200
    assert login.headers["Cache-Control"] == "no-store"
    token = login.json()
    assert token["expires_in"] == 900
    me = client.get(f"{PREFIX}/me", headers={"Authorization": f"Bearer {token['access_token']}"})
    assert me.json() == {
        "id": me.json()["id"], "username": "employee", "display_name": "报修员工",
        "role": "employee", "is_active": True,
    }
    assert client.get("/api/work-orders").status_code == 404


def test_token_checks_and_live_role_changes(client, db_url, headers):
    now = datetime.now(UTC)
    expired = jwt.encode(
        {"sub": "1", "iss": ISSUER, "aud": AUDIENCE, "iat": now - timedelta(minutes=20),
         "exp": now - timedelta(minutes=5)},
        TEST_SECRET, algorithm="HS256",
    )
    assert client.get(f"{PREFIX}/me", headers={"Authorization": f"Bearer {expired}"}).status_code == 401

    assert client.get(f"{PREFIX}/users/technicians", headers=headers["employee"]).status_code == 403
    with connect(db_url) as connection:
        connection.execute("UPDATE users SET role = 'supervisor' WHERE username = 'employee'")
    directory = client.get(f"{PREFIX}/users/technicians?page_size=1", headers=headers["employee"])
    assert directory.status_code == 200
    assert directory.json()["total"] == 2
    assert set(directory.json()["items"][0]) == {"id", "display_name"}
    with connect(db_url) as connection:
        connection.execute("UPDATE users SET is_active = false WHERE username = 'employee'")
    assert client.get(f"{PREFIX}/me", headers=headers["employee"]).status_code == 401
    inactive = client.post(f"{PREFIX}/auth/login", json={"username": "employee", "password": TEST_PASSWORD})
    assert inactive.status_code == 401


def test_login_rate_limit_has_retry_after(db_url, monkeypatch):
    monkeypatch.setenv("REPAIR_LOGIN_LIMIT_ATTEMPTS", "2")
    with TestClient(create_app(db_url, TEST_SECRET)) as client:
        credentials = {"username": "missing", "password": "invalid"}
        for _ in range(2):
            assert client.post(f"{PREFIX}/auth/login", json=credentials).status_code == 401
        limited = client.post(f"{PREFIX}/auth/login", json=credentials)
        assert limited.status_code == 429
        assert int(limited.headers["Retry-After"]) > 0


def test_write_key_and_payload_validation(client, headers, write_headers):
    payload = {"asset_code": "b-42", "name": "泵", "model": "P-42", "location": "泵房"}
    url = f"{PREFIX}/devices"
    assert client.post(url, json=payload, headers=headers["supervisor"]).status_code == 400
    malformed = {**headers["supervisor"], "Idempotency-Key": "too-short"}
    assert client.post(url, json=payload, headers=malformed).json()["error"]["code"] == "invalid_idempotency_key"
    assert client.post(url, json=payload, headers=write_headers("employee")).status_code == 403
    assert client.post(url, json={**payload, "status": "retired"}, headers=write_headers()).status_code == 422
    assert client.post(url, json={**payload, "location": "A\u0000B"}, headers=write_headers()).status_code == 422
    surrogate = client.post(
        url, content=br'{"asset_code":"A","name":"\ud800","model":"M","location":"L"}',
        headers={**write_headers(), "Content-Type": "application/json"},
    )
    assert surrogate.status_code == 422
    assert client.get(f"{PREFIX}/devices/9223372036854775808", headers=headers["employee"]).status_code == 422
