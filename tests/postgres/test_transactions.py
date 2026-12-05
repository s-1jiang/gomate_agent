import json
import time
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.core.errors import AppError
from app.core.identity import AuthContext
from app.db.database import Database
from app.db.postgres import lock_resource
from app.db.repositories import AuthRepository, ConversationRepository, RunRepository
from app.jobs.repository import QueueRepository
from app.main import create_app
from app.observability.repository import ObservationRepository
from app.retrieval.repository import KnowledgeRepository
from app.schemas.knowledge import DocumentCreate
from app.security.admission import Rule, reserve_rules


def identity(database, name):
    user = AuthRepository(database).register(name, "hash")
    auth = AuthContext(user["id"], name)
    session = ConversationRepository(database, auth).create("公开测试")["id"]
    return auth, session


def test_parallel_migrations_are_atomic_repeatable_and_checked(pg_settings):
    def migrate(_):
        database = Database.from_settings(pg_settings)
        try:
            database.migrate()
        finally:
            database.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(migrate, range(4)))
    database = Database.from_settings(pg_settings)
    try:
        with database.connect(write=True) as connection:
            assert connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 9
            connection.execute(
                "UPDATE schema_migrations SET checksum='tampered' WHERE version=?",
                ("0001_foundation",),
            )
        with pytest.raises(AppError) as error:
            database.migrate()
        assert error.value.code == "MIGRATION_CHANGED"
    finally:
        database.close()


def test_real_constraints_case_insensitive_login_and_transaction_rollback(pg_database):
    auth, session = identity(pg_database, "Alice")
    assert AuthRepository(pg_database).find_user("aLiCe")["id"] == auth.user_id
    with pytest.raises(AppError) as error:
        AuthRepository(pg_database).register("ALICE", "hash")
    assert error.value.code == "USERNAME_TAKEN"
    bob, _ = identity(pg_database, "bob")
    with pytest.raises(psycopg.IntegrityError), pg_database.connect(write=True) as connection:
        connection.execute(
            "INSERT INTO messages(id,user_id,session_id,role,content,created_at) "
            "VALUES ('forged',?,?,'user','text','2026')",
            (bob.user_id, session),
        )
    with pg_database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_competing_api_instances_preserve_global_capacity_and_idempotency(pg_database, pg_settings):
    settings = pg_settings.model_copy(
        update={"task_execution_mode": "queue", "global_max_active_runs": 3}
    )
    people = [identity(pg_database, "user" + str(index)) for index in range(12)]

    def accept(item):
        database = Database.from_settings(settings)
        auth, session = item
        try:
            return RunRepository(database, auth).accept(session, "one", "你好", settings)[0]["id"]
        except AppError as error:
            return error.code
        finally:
            database.close()

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(accept, people))
    assert results.count("SYSTEM_CAPACITY") == 9
    winner = next(index for index, result in enumerate(results) if result != "SYSTEM_CAPACITY")
    with ThreadPoolExecutor(max_workers=8) as pool:
        repeated = list(pool.map(accept, [people[winner]] * 8))
    assert set(repeated) == {results[winner]}
    with pg_database.connect() as connection:
        for table in ("messages", "runs", "run_jobs"):
            assert connection.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] == 3


def test_duplicate_worker_claim_and_parallel_finish_only_commit_one_answer(
    pg_database, pg_settings
):
    auth, session = identity(pg_database, "owner")
    config = pg_settings.model_copy(update={"task_execution_mode": "queue"})
    run, _ = RunRepository(pg_database, auth).accept(session, "one", "你好", config)

    def start(index):
        return RunRepository(pg_database, auth).start(run["id"], "worker" + str(index))

    with ThreadPoolExecutor(max_workers=8) as pool:
        claimed = [row for row in pool.map(start, range(8)) if row]
    assert len(claimed) == 1
    token = claimed[0]["fencing_token"]

    def finish(_):
        return RunRepository(pg_database, auth).finish(
            run["id"], token, "公开回复", [], "no_matches", {"tool": 0, "llm": 0, "external": 0}
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert list(pool.map(finish, range(6))).count(True) == 1
    assert len(ConversationRepository(pg_database, auth).messages(session, 100, None)) == 2
    assert ObservationRepository(pg_database).summary(user_id=auth.user_id)["runs"] == {
        "succeeded": 1
    }


def test_outbox_skip_locked_allows_other_publisher_to_make_progress(pg_database, pg_settings):
    config = pg_settings.model_copy(update={"task_execution_mode": "queue"})
    ids = []
    for index in range(2):
        auth, session = identity(pg_database, "owner" + str(index))
        ids.append(RunRepository(pg_database, auth).accept(session, "one", "你好", config)[0]["id"])
    with pg_database.connect(write=True) as held:
        held.execute("SELECT 1 FROM run_jobs WHERE run_id=? FOR UPDATE", (ids[0],))
        claimed = QueueRepository(pg_database).claim_publication()
        assert claimed[0] == ids[1]
    assert QueueRepository(pg_database).claim_publication()[0] == ids[0]


def test_shared_quota_race_rejects_without_partial_debits(pg_database):
    def reserve(_):
        try:
            with pg_database.connect(write=True) as connection:
                reserve_rules(connection, [Rule("global", "all", 2, 60)])
            return True
        except AppError as error:
            assert error.code == "RATE_LIMITED"
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(reserve, range(8))).count(True) == 2
    with pg_database.connect() as connection:
        assert connection.execute("SELECT hits FROM admission_limits").fetchone()[0] == 2


def test_lock_wait_and_pool_wait_are_bounded_and_pool_recovers(pg_database, pg_settings):
    with pg_database.connect(write=True) as first:
        lock_resource(first, "held")
        started = time.monotonic()
        with (
            pytest.raises(AppError) as error,
            pg_database.connect(write=True, timeout=0.05) as second,
        ):
            lock_resource(second, "held")
        assert error.value.code == "DATABASE_UNAVAILABLE" and time.monotonic() - started < 2
    one = Database.from_settings(pg_settings.model_copy(update={"database_pool_size": 1}))
    try:
        with one.connect():
            with pytest.raises(AppError) as error, one.connect(timeout=0.05):
                pass
        assert error.value.code == "DATABASE_UNAVAILABLE"
        with one.connect() as connection:
            assert connection.execute("SELECT 1").fetchone()[0] == 1
    finally:
        one.close()


def test_knowledge_sources_and_full_http_answer_survive_app_recreation(pg_settings):
    async def model(messages, budget, **kwargs):
        await budget.reserve("llm")
        from eval.expert_fixtures import knowledge_reply

        if decision := knowledge_reply([message.model_dump() for message in messages]):
            return json.dumps(decision)
        return json.dumps({"kind": "answer", "answer": "周六图书馆集合。[R1]", "tasks": []})

    app = create_app(pg_settings)
    with TestClient(app) as client:
        body = {"username": "Alice", "password": "temporary-test-password"}
        assert client.post("/api/v1/auth/register", json=body).status_code == 201
        headers = {
            "Authorization": "Bearer "
            + client.post("/api/v1/auth/login", json={**body, "username": "alice"}).json()[
                "access_token"
            ]
        }
        session = client.post("/api/v1/conversations", headers=headers, json={}).json()["id"]
        created = client.post(
            "/api/v1/knowledge/documents",
            headers=headers,
            json={
                "title": "活动",
                "scope": "session",
                "session_id": session,
                "content": "周六图书馆集合",
            },
        )
        assert created.status_code == 201
        app.state.chat.model.complete = model
        accepted = client.post(
            f"/api/v1/conversations/{session}/messages",
            headers=headers,
            json={"content": "活动在哪里集合？", "client_message_id": "one"},
        )
        assert accepted.status_code == 202
        run = client.get("/api/v1/runs/" + accepted.json()["id"], headers=headers).json()
        assert run["status"] == "succeeded"
        assert client.get("/health/ready").json()["database"] == "postgresql"
    with TestClient(create_app(pg_settings)) as client:
        messages = client.get(f"/api/v1/conversations/{session}/messages", headers=headers).json()
        assert messages[-1]["sources"][0]["cited"] and messages[-1]["sources"][0]["available"]
        assert client.get("/api/v1/observability/summary", headers=headers).json()["runs"] == {
            "succeeded": 1
        }


def test_deleted_evidence_cannot_be_committed_and_cancel_fences_result(pg_database, pg_settings):
    auth, session = identity(pg_database, "owner")
    repository = RunRepository(pg_database, auth)
    doc = KnowledgeRepository(pg_database, auth).create(
        DocumentCreate(title="活动", scope="session", session_id=session, content="图书馆活动")
    )
    sources = KnowledgeRepository(pg_database, auth).search(session, "图书馆")
    run, _ = repository.accept(session, "one", "活动", pg_settings)
    token = repository.start(run["id"])["fencing_token"]
    KnowledgeRepository(pg_database, auth).delete(doc["id"])
    with pytest.raises(AppError) as error:
        repository.finish(
            run["id"], token, "旧资料", sources, "retrieved", {"tool": 0, "llm": 0, "external": 0}
        )
    assert error.value.code == "KNOWLEDGE_CHANGED"
    repository.cancel(run["id"])
    assert not repository.finish(
        run["id"], token, "晚到的回复", [], "no_matches", {"tool": 0, "llm": 0, "external": 0}
    )


def test_expired_quota_cleanup_skips_rows_locked_by_another_instance(pg_database):
    with pg_database.connect(write=True) as connection:
        connection.executemany(
            "INSERT INTO admission_limits(key,hits,expires_at) VALUES (?,1,1)",
            [("held",), ("free",)],
        )
    with pg_database.connect(write=True) as held:
        held.execute("SELECT 1 FROM admission_limits WHERE key='held' FOR UPDATE")
        QueueRepository(pg_database).maintain(30)
        with pg_database.connect() as connection:
            assert [row[0] for row in connection.execute("SELECT key FROM admission_limits")] == [
                "held"
            ]
    QueueRepository(pg_database).maintain(30)
    with pg_database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM admission_limits").fetchone()[0] == 0


def test_pool_waiting_queue_is_bounded(pg_settings):
    database = Database.from_settings(
        pg_settings.model_copy(update={"database_pool_size": 1, "database_pool_max_waiting": 1})
    )

    def wait():
        with database.connect(timeout=2):
            return True

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            with database.connect():
                pending = executor.submit(wait)
                deadline = time.monotonic() + 1
                while database.postgres.pool.get_stats().get("requests_waiting", 0) != 1:
                    assert time.monotonic() < deadline
                    time.sleep(0.005)
                start = time.monotonic()
                with pytest.raises(AppError) as error, database.connect(timeout=1):
                    pass
                assert error.value.code == "DATABASE_UNAVAILABLE" and time.monotonic() - start < 0.5
            assert pending.result(timeout=2)
    finally:
        database.close()
