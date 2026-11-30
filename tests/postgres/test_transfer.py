from uuid import uuid4

import pytest

from app.core.config import Settings
from app.core.errors import AppError
from app.core.identity import AuthContext
from app.db.database import Database
from app.db.repositories import AuthRepository, ConversationRepository, RunRepository
from app.db.transfer import transfer
from app.observability.repository import ObservationRepository
from app.retrieval.repository import KnowledgeRepository
from app.schemas.knowledge import DocumentCreate


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "source.db"
    database = Database(path)
    database.migrate()
    user = AuthRepository(database).register("MigratedOwner", "existing-password-hash")
    auth = AuthContext(user["id"], "MigratedOwner")
    AuthRepository(database).store_token("existing-token-digest", auth.user_id, 9999999999)
    config = Settings(
        _env_file=None, database_url="", database_path=path, task_execution_mode="queue"
    )
    AuthRepository(database).reserve_login("MigratedOwner", "test", config)
    session = ConversationRepository(database, auth).create("迁移测试")["id"]
    KnowledgeRepository(database, auth).create(
        DocumentCreate(
            title="旧资料", scope="session", session_id=session, content="图书馆周六活动"
        )
    )
    sources = KnowledgeRepository(database, auth).search(session, "图书馆")
    run, _ = RunRepository(database, auth).accept(session, "one", "活动在哪里", config)
    token = RunRepository(database, auth).start(run["id"], "old-worker")["fencing_token"]
    RunRepository(database, auth).finish(
        run["id"], token, "图书馆。[R1]", sources, "retrieved", {"tool": 1, "external": 1, "llm": 1}
    )
    ObservationRepository(database).record_provider(
        {
            "id": str(uuid4()),
            "run_id": run["id"],
            "provider": "deepseek",
            "operation": "completion",
            "status": "succeeded",
            "error_code": None,
            "duration_ms": 1.5,
            "input_tokens": 10,
            "output_tokens": 5,
        }
    )
    return path, database, auth, session


def test_snapshot_copy_preserves_login_history_sources_and_is_repeatable(source, pg_database):
    path, _, auth, session = source
    summary = transfer(path)
    result = transfer(path, pg_database, mode="apply")
    assert result["status"] == "imported" and result["tables"] == summary["tables"]
    assert transfer(path, pg_database, mode="verify")["status"] == "verified"
    assert transfer(path, pg_database, mode="apply")["status"] == "already_imported"
    assert AuthRepository(pg_database).authenticate("existing-token-digest")["id"] == auth.user_id
    assert (
        AuthRepository(pg_database).find_user("migratedowner")["password_hash"]
        == "existing-password-hash"
    )
    messages = ConversationRepository(pg_database, auth).messages(session, 100, None)
    assert len(messages) == 2 and messages[-1]["sources"][0]["available"]
    assert messages[-1]["sources"][0]["scope"] == "session"
    assert (
        ObservationRepository(pg_database).summary(user_id=auth.user_id)["token_usage"][
            "input_tokens"
        ]
        == 10
    )


def test_nonempty_target_is_not_overwritten(source, pg_database):
    AuthRepository(pg_database).register("targetowner", "hash")
    with pytest.raises(AppError) as error:
        transfer(source[0], pg_database, mode="apply")
    assert error.value.code == "IMPORT_TARGET_NOT_EMPTY"
    with pg_database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_snapshot_preserves_vectors_and_retrieval_allocations(source, pg_database):
    import json

    from app.retrieval.provider import RetrievalProvider
    from app.retrieval.store import RetrievalStore

    path, database, auth, _ = source
    settings = Settings(_env_file=None, database_url="", database_path=path)
    with database.connect() as connection:
        chunk = dict(connection.execute("SELECT * FROM knowledge_chunks LIMIT 1").fetchone())
    job = RetrievalStore(database, auth).enqueue(chunk["document_id"], "test-profile")
    with database.connect(write=True) as connection:
        connection.execute(
            "INSERT INTO knowledge_embeddings(chunk_id,user_id,profile,dimensions,"
            "content_hash,embedding_json) "
            "VALUES (?,?,?,2,?,?)",
            (
                chunk["id"],
                auth.user_id,
                "test-profile",
                chunk["content_hash"],
                json.dumps([0.6, 0.8]),
            ),
        )
    provider = RetrievalProvider(database, settings)
    call = provider.reserve(auth, "embeddings", 300)
    provider.sent(call, auth)
    provider.settle(call, sent=True, code="RAG_USAGE_UNKNOWN")
    assert transfer(path, pg_database, mode="apply")["status"] == "imported"
    with pg_database.connect() as connection:
        row = connection.execute(
            "SELECT state,input_units FROM retrieval_provider_calls WHERE id=?", (call,)
        ).fetchone()
        assert tuple(row) == ("unknown", 300)
        assert json.loads(
            connection.execute("SELECT embedding_json FROM knowledge_embeddings").fetchone()[0]
        ) == [0.6, 0.8]
        assert connection.execute("SELECT id FROM knowledge_index_jobs").fetchone()[0] == job["id"]


def test_failed_verification_rolls_back_every_imported_table(source, pg_database, monkeypatch):
    from app.db import transfer as module

    original = module.verify_target

    def fail(*args):
        raise AppError("IMPORT_CONTENT_MISMATCH", "synthetic failure", 409)

    monkeypatch.setattr(module, "verify_target", fail)
    with pytest.raises(AppError):
        transfer(source[0], pg_database, mode="apply")
    with pg_database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM data_imports").fetchone()[0] == 0
    monkeypatch.setattr(module, "verify_target", original)
    assert transfer(source[0], pg_database, mode="apply")["status"] == "imported"


def test_active_source_is_rejected_before_target_writes(source, pg_database):
    path, database, auth, session = source
    RunRepository(database, auth).accept(
        session, "two", "尚在排队", Settings(_env_file=None, database_url="")
    )
    with pytest.raises(AppError) as error:
        transfer(path, pg_database, mode="apply")
    assert error.value.code == "IMPORT_ACTIVE_RUNS"
    with pg_database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0


def test_verification_detects_changed_target_content(source, pg_database):
    transfer(source[0], pg_database, mode="apply")
    with pg_database.connect(write=True) as connection:
        connection.execute("UPDATE messages SET content='changed' WHERE role='assistant'")
    with pytest.raises(AppError) as error:
        transfer(source[0], pg_database, mode="verify")
    assert error.value.code == "IMPORT_CONTENT_MISMATCH"
