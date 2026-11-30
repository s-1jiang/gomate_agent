import asyncio
import json

import httpx
import pytest

from app.core.identity import AuthContext
from app.db.repositories import AuthRepository, ConversationRepository
from app.retrieval.indexing import KnowledgeIndexer
from app.retrieval.provider import RetrievalProvider
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.service import RetrievalService
from app.retrieval.vector import initialize
from app.schemas.knowledge import DocumentCreate


@pytest.mark.parametrize("approximate", [False, True])
def test_native_vector_setup_backfill_and_scoped_search(pg_database, pg_settings, approximate):
    with pg_database.connect() as connection:
        if not connection.execute("SELECT to_regtype('public.vector')").fetchone()[0]:
            pytest.skip("pgvector extension is required for native-vector tests")
    pg_settings.rag_api_key = "synthetic-key"
    pg_settings.rag_embedding_dimensions = 2
    user = AuthRepository(pg_database).register("native-reader", "synthetic-hash")
    auth = AuthContext(user["id"], "native-reader")
    session = ConversationRepository(pg_database, auth).create("native")["id"]
    private = ConversationRepository(pg_database, auth).create("hidden")["id"]
    expected = KnowledgeRepository(pg_database, auth).create(
        DocumentCreate(
            title="休息区",
            content="适合午休和阅读。",
            scope="session",
            session_id=session,
        ),
        settings=pg_settings,
    )
    hidden = KnowledgeRepository(pg_database, auth).create(
        DocumentCreate(
            title="secret-title",
            content="private-body",
            scope="session",
            session_id=private,
        ),
        settings=pg_settings,
    )

    def handle(request):
        payload = json.loads(request.content)
        if request.url.path.endswith("embeddings"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": i, "embedding": [1, 0]} for i in range(len(payload["input"]))
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": i, "relevance_score": 0.9} for i in range(len(payload["documents"]))
                ]
            },
        )

    provider = RetrievalProvider(pg_database, pg_settings, transport=httpx.MockTransport(handle))
    indexer = KnowledgeIndexer(pg_database, pg_settings, provider=provider)
    asyncio.run(indexer.tick())
    asyncio.run(indexer.tick())
    assert initialize(pg_database, 2, hnsw=approximate)["status"] == "dry_run"
    initialize(pg_database, 2, apply=True, hnsw=approximate)
    initialize(pg_database, 2, apply=True, hnsw=approximate)
    pg_settings.rag_vector_backend = "pgvector"
    pg_settings.rag_pgvector_approximate = approximate
    result = asyncio.run(
        RetrievalService(pg_database, pg_settings, provider=provider).search(auth, session, "小憩")
    )
    assert result["sources"][0]["document_id"] == expected["id"]
    assert hidden["id"] not in [item["document_id"] for item in result["sources"]]
    assert result["diagnostics"]["dense_state"] == "ready"
    assert not result["diagnostics"]["fallback_codes"]
    with pg_database.connect() as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM knowledge_embeddings WHERE embedding IS NOT NULL"
            ).fetchone()[0]
            == 2
        )
