import hashlib
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.core.errors import AppError
from app.core.identity import AuthContext
from app.db.database import Database
from app.db.repositories import AuthRepository, ConversationRepository, RunRepository
from app.security.admission import AdmissionLimiter, PasswordWorkLimiter, Rule, reserve_rules


def context(database, name):
    user = AuthRepository(database).register(name, "test-only-hash")
    auth = AuthContext(user["id"], name)
    session = ConversationRepository(database, auth).create("test")["id"]
    return auth, session


def test_quota_is_shared_across_repository_instances_and_restarts(client, settings):
    settings.register_requests_per_ip = 1
    AdmissionLimiter(client.app.state.database, settings).reserve("register", address="203.0.113.9")
    with pytest.raises(AppError) as error:
        AdmissionLimiter(Database(settings.database_path), settings).reserve(
            "register", address="203.0.113.9"
        )
    assert error.value.code == "RATE_LIMITED" and error.value.retry_after >= 1
    with client.app.state.database.connect() as connection:
        assert "203.0.113.9" not in str(
            [tuple(row) for row in connection.execute("SELECT * FROM admission_limits")]
        )


def test_window_reset_and_atomic_multi_rule_reservation(client):
    database = client.app.state.database
    with database.connect(write=True) as connection:
        reserve_rules(
            connection, [Rule("ip", "alice", 3, 60), Rule("global", "all", 1, 60)], now=1200
        )
    with database.connect(write=True) as connection:
        with pytest.raises(AppError):
            reserve_rules(
                connection, [Rule("ip", "bob", 3, 60), Rule("global", "all", 1, 60)], now=1201
            )
        key = hashlib.sha256(b"ip\0bob").hexdigest()
        assert (
            connection.execute("SELECT * FROM admission_limits WHERE key=?", (key,)).fetchone()
            is None
        )
    with database.connect(write=True) as connection:
        reserve_rules(connection, [Rule("global", "all", 1, 60)], now=1261)


def test_global_run_capacity_is_atomic_under_competing_users(client, settings):
    config = settings.model_copy(
        # Check capacity atomicity independently of the short lock timeout tested below.
        update={
            "task_execution_mode": "queue",
            "global_max_active_runs": 3,
            "admission_db_timeout_seconds": 5,
        }
    )
    database = client.app.state.database
    identities = [context(database, f"user{index}") for index in range(9)]

    def accept(item):
        auth, session = item
        try:
            RunRepository(database, auth).accept(session, "one", "你好", config, address="same-nat")
            return "accepted"
        except AppError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=9) as pool:
        outcomes = list(pool.map(accept, identities))
    assert outcomes.count("accepted") == 3 and outcomes.count("SYSTEM_CAPACITY") == 6
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 3
        assert connection.execute("SELECT COUNT(*) FROM run_jobs").fetchone()[0] == 3
        assert connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 3


def test_idempotent_retry_remains_available_at_capacity_and_rejected_jobs_are_not_saved(
    client, login, settings
):
    headers = login()
    me = client.get("/api/v1/me", headers=headers).json()
    auth = AuthContext(me["id"], me["username"])
    database = client.app.state.database
    settings.global_max_active_runs = settings.run_requests_per_user = 1
    first = client.post("/api/v1/conversations", headers=headers, json={}).json()["id"]
    second = client.post("/api/v1/conversations", headers=headers, json={}).json()["id"]
    config = settings.model_copy(update={"task_execution_mode": "queue"})
    run, _ = RunRepository(database, auth).accept(first, "one", "你好", config, address="unknown")
    body = {"client_message_id": "one", "content": "你好"}
    path = f"/api/v1/conversations/{first}/messages"
    for _ in range(3):
        response = client.post(path, headers=headers, json=body)
        assert response.status_code == 202 and response.json()["id"] == run["id"]
    response = client.post(f"/api/v1/conversations/{second}/messages", headers=headers, json=body)
    assert response.status_code == 503 and response.json()["error"]["code"] == "SYSTEM_CAPACITY"
    client.post(f"/api/v1/runs/{run['id']}/cancel", headers=headers)
    response = client.post(f"/api/v1/conversations/{second}/messages", headers=headers, json=body)
    assert response.status_code == 429 and int(response.headers["Retry-After"]) > 0
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM run_jobs").fetchone()[0] == 1


def test_registration_quota_precedes_password_hashing_and_forwarded_headers_cannot_bypass_it(
    client, settings, monkeypatch
):
    settings.register_requests_per_ip = 1
    calls = []
    monkeypatch.setattr(
        "app.services.auth.hash_password", lambda password: calls.append(1) or "test-hash"
    )
    body = {"username": "first", "password": "private-password-canary"}
    assert client.post("/api/v1/auth/register", json=body).status_code == 201
    response = client.post(
        "/api/v1/auth/register",
        json={**body, "username": "second"},
        headers={"X-Real-IP": "203.0.113.7", "X-Forwarded-For": "203.0.113.7"},
    )
    assert response.status_code == 429 and len(calls) == 1
    assert "private-password-canary" not in response.text


def test_password_hash_work_has_a_shared_per_app_bound(client, monkeypatch):
    client.app.state.auth.password_work = PasswordWorkLimiter(1)
    calls = []
    monkeypatch.setattr(
        "app.services.auth.hash_password", lambda password: calls.append(1) or "test-hash"
    )
    body = {"username": "first", "password": "temporary-password"}
    with client.app.state.auth.password_work.reserve():
        response = client.post("/api/v1/auth/register", json=body)
        assert response.status_code == 503 and response.json()["error"]["code"] == "AUTH_BUSY"
        assert not calls
    assert client.post("/api/v1/auth/register", json=body).status_code == 201


def test_database_contention_returns_a_bounded_retryable_admission_error(client, settings):
    settings.admission_db_timeout_seconds = 0.02
    with client.app.state.database.connect(write=True):
        with pytest.raises(AppError) as error:
            AdmissionLimiter(client.app.state.database, settings).reserve(
                "register", address="test"
            )
    assert error.value.code == "ADMISSION_UNAVAILABLE" and error.value.retry_after == 1
