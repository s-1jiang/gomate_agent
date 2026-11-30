import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from app.core.errors import AppError
from app.core.identity import AuthContext
from app.db.database import Database
from app.db.repositories import AuthRepository, ConversationRepository
from app.retrieval.indexing import KnowledgeIndexer
from app.retrieval.provider import RetrievalProvider
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.service import RetrievalService
from app.schemas.knowledge import DocumentCreate


def identity(database, username):
    user = AuthRepository(database).register(username, "synthetic-hash")
    auth = AuthContext(user["id"], username)
    session = ConversationRepository(database, auth).create("private")["id"]
    return auth, session


def test_postgres_hybrid_index_acl_and_delete(pg_database, pg_settings):
    pg_settings.rag_api_key = "synthetic-key"
    pg_settings.rag_embedding_dimensions = 2
    alice, session = identity(pg_database, "rag-alice")
    bob, private = identity(pg_database, "rag-bob")
    KnowledgeRepository(pg_database, bob).create(
        DocumentCreate(
            title="private-title",
            content="private-content",
            scope="session",
            session_id=private,
        )
    )
    doc = KnowledgeRepository(pg_database, alice).create(
        DocumentCreate(
            title="阅读室",
            content="阅读室开放，适合午休。",
            scope="session",
            session_id=session,
        ),
        settings=pg_settings,
    )
    sent = []

    def handle(request):
        data = json.loads(request.content)
        sent.append(data)
        if request.url.path.endswith("embeddings"):
            return httpx.Response(
                200,
                json={
                    "data": [{"index": i, "embedding": [1, 0]} for i in range(len(data["input"]))],
                    "usage": {"total_tokens": 10},
                },
            )
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": i, "relevance_score": 0.8} for i in range(len(data["documents"]))
                ],
                "usage": {"total_tokens": 5},
            },
        )

    provider = RetrievalProvider(pg_database, pg_settings, transport=httpx.MockTransport(handle))
    indexer = KnowledgeIndexer(pg_database, pg_settings, provider=provider)
    asyncio.run(indexer.tick())
    result = asyncio.run(
        RetrievalService(pg_database, pg_settings, provider=provider).search(alice, session, "小憩")
    )
    assert result["sources"][0]["document_id"] == doc["id"]
    assert result["diagnostics"]["rerank_applied"]
    assert "private-content" not in json.dumps(sent)
    KnowledgeRepository(pg_database, alice).delete(doc["id"])
    with pg_database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM knowledge_embeddings").fetchone()[0] == 0
        assert (
            connection.execute("SELECT COUNT(*) FROM retrieval_provider_calls").fetchone()[0] == 3
        )


def test_retrieval_admission_is_shared_across_independent_pools(pg_database, pg_settings):
    auth, _ = identity(pg_database, "rag-capacity")
    pg_settings.rag_global_concurrency = 2

    def reserve(_):
        database = Database.from_settings(pg_settings)
        try:
            return RetrievalProvider(database, pg_settings).reserve(auth, "embeddings", 100)
        except AppError as error:
            return error.code
        finally:
            database.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(reserve, range(8)))
    assert sum(item == "RAG_CAPACITY" for item in results) == 6
    with pg_database.connect() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM retrieval_provider_calls").fetchone()[0] == 2
        )


def test_index_reclaim_fences_old_worker(pg_database, pg_settings):
    pg_settings.rag_api_key = "synthetic-key"
    pg_settings.rag_embedding_dimensions = 2
    auth, session = identity(pg_database, "rag-fence")
    KnowledgeRepository(pg_database, auth).create(
        DocumentCreate(
            title="阅读室",
            content="可阅读。",
            scope="session",
            session_id=session,
        ),
        settings=pg_settings,
    )
    first = KnowledgeIndexer(pg_database, pg_settings)
    old = first.claim()
    assert old
    assert KnowledgeIndexer(pg_database, pg_settings).claim() is None
    rows = first.batch(old)
    with pg_database.connect(write=True) as connection:
        connection.execute("UPDATE knowledge_index_jobs SET lease_until=0 WHERE id=?", (old["id"],))
    replacement = KnowledgeIndexer(pg_database, pg_settings).claim()
    assert replacement["fencing_token"] > old["fencing_token"]
    with pytest.raises(AppError) as error:
        first.save(old, rows, [[1, 0]])
    assert error.value.code == "RAG_JOB_CHANGED"
    first.save(replacement, rows, [[1, 0]])
    with pg_database.connect() as connection:
        assert connection.execute("SELECT state FROM knowledge_index_jobs").fetchone()[0] == "ready"
