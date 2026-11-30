import asyncio
import json

import httpx
import pytest

from app.core.errors import AppError
from app.core.identity import AuthContext
from app.db.repositories import AuthRepository, ConversationRepository, RunRepository
from app.retrieval.indexing import KnowledgeIndexer
from app.retrieval.provider import RetrievalProvider, profile
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.service import RetrievalService
from app.retrieval.store import RetrievalStore
from app.runtime.execution import AgentRuntime
from app.schemas.knowledge import DocumentCreate
from app.tools.budget import RunBudget


def setup(database, username="reader"):
    user = AuthRepository(database).register(username, "synthetic-password-hash")
    auth = AuthContext(user["id"], username)
    session = ConversationRepository(database, auth).create("Retrieval test")["id"]
    return auth, session


def add(database, auth, session, title, text, *, settings=None):
    return KnowledgeRepository(database, auth).create(
        DocumentCreate(title=title, content=text, scope="session", session_id=session),
        settings=settings,
    )


class Supplier:
    def __init__(self):
        self.calls = []
        self.fail_rerank = False
        self.bad_index = False
        self.bad_vector = False
        self.on_query = None

    def handle(self, request):
        payload = json.loads(request.content)
        self.calls.append((request.url.path, payload))
        if request.url.path.endswith("embeddings"):
            texts = payload["input"]
            if self.on_query and len(texts) == 1 and "\n" not in texts[0]:
                self.on_query()
            rows = []
            for index, text in enumerate(texts):
                # Fixture semantics are independent of the scorer's expected document IDs.
                vector = [0, 1] if "夜跑" in text else [1, 0]
                rows.append({"index": index, "embedding": [1] if self.bad_vector else vector})
            return httpx.Response(
                200, json={"data": list(reversed(rows)), "usage": {"total_tokens": 12}}
            )
        if self.fail_rerank:
            return httpx.Response(503, text="private-provider-response")
        rows = [
            {"index": index, "relevance_score": 0.95 if "午休" in text else 0.25}
            for index, text in enumerate(payload["documents"])
        ]
        if self.bad_index:
            rows[0]["index"] = 9999
        return httpx.Response(
            200,
            json={
                "results": list(reversed(rows)),
                "meta": {"tokens": {"input_tokens": 8, "output_tokens": 0}},
            },
        )


@pytest.fixture
def stack(client, settings):
    settings.rag_api_key = "synthetic-rag-key"
    settings.rag_embedding_dimensions = 2
    database = client.app.state.database
    supplier = Supplier()
    provider = RetrievalProvider(database, settings, transport=httpx.MockTransport(supplier.handle))
    service = RetrievalService(database, settings, provider=provider)
    client.app.state.retrieval = service
    client.app.state.chat.retrieval = service
    return database, supplier, service, KnowledgeIndexer(database, settings, provider=provider)


def test_hybrid_fusion_rerank_and_acl_before_supplier(stack, settings):
    database, supplier, service, indexer = stack
    auth, session = setup(database)
    first = add(
        database, auth, session, "休息点", "馆内设有午休区，可小憩和阅读。", settings=settings
    )
    add(database, auth, session, "阅读", "阅读区推荐阅读与阅读活动。", settings=settings)
    other_session = ConversationRepository(database, auth).create("private")["id"]
    add(database, auth, other_session, "secret-session", "secret-session-body")
    outsider, outsider_session = setup(database, "outsider")
    add(database, outsider, outsider_session, "other-owner", "other-owner-secret")

    async def execute():
        while await indexer.tick():
            pass
        return await service.search(auth, session, "阅读的地方", limit=2)

    result = asyncio.run(execute())
    assert result["sources"][0]["document_id"] == first["id"]
    assert result["diagnostics"]["method"] == "hybrid_rrf"
    assert result["diagnostics"]["rerank_applied"]
    assert result["sources"][0]["rerank_score"] == 0.95
    assert all(item["rrf_score"] > 0 for item in result["sources"])
    serialized = json.dumps(supplier.calls, ensure_ascii=False)
    assert "secret-session" not in serialized and "other-owner" not in serialized
    assert all(item["scope"] == "session" for item in result["sources"])
    assert [item["label"] for item in result["sources"]] == ["R1", "R2"]


def test_dense_can_recall_without_keyword_overlap_and_model_drift_is_not_reused(stack, settings):
    database, _, service, indexer = stack
    auth, session = setup(database)
    doc = add(database, auth, session, "静谧空间", "馆内设有午休区，可小憩。", settings=settings)
    asyncio.run(indexer.tick())
    result = asyncio.run(service.search(auth, session, "安静的地方"))
    assert result["diagnostics"]["lexical_candidates"] == 0
    assert result["sources"][0]["document_id"] == doc["id"]
    settings.rag_embedding_model = "another-model"
    changed = asyncio.run(service.search(auth, session, "安静的地方"))
    assert changed["sources"] == [] and changed["diagnostics"]["dense_state"] == "not_indexed"


@pytest.mark.parametrize("bad_index", [False, True])
def test_rerank_failure_keeps_rrf_order_and_diagnostics(stack, settings, bad_index):
    database, supplier, service, indexer = stack
    auth, session = setup(database)
    add(database, auth, session, "阅读区", "阅读时可休息。", settings=settings)
    asyncio.run(indexer.tick())
    supplier.fail_rerank = not bad_index
    supplier.bad_index = bad_index
    result = asyncio.run(service.search(auth, session, "阅读"))
    assert result["sources"] and not result["diagnostics"]["rerank_applied"]
    assert not result["sources"][0]["rerank_applied"]
    expected = "RAG_PROVIDER_RESPONSE" if bad_index else "RAG_PROVIDER_UNAVAILABLE"
    assert result["diagnostics"]["fallback_codes"] == [expected]


def test_deleted_source_during_remote_query_is_rejected(stack, settings):
    database, supplier, service, indexer = stack
    auth, session = setup(database)
    doc = add(database, auth, session, "阅读区", "阅读与午休。", settings=settings)
    asyncio.run(indexer.tick())
    supplier.on_query = lambda: KnowledgeRepository(database, auth).delete(doc["id"])
    with pytest.raises(AppError, match="资料已变化"):
        asyncio.run(service.search(auth, session, "阅读"))
    assert not any(path.endswith("rerank") for path, _ in supplier.calls)
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM knowledge_embeddings").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM knowledge_terms").fetchone()[0] == 0


def test_completed_retrieval_is_reused_under_original_run_budget(stack, settings):
    database, supplier, service, indexer = stack
    auth, session = setup(database)
    add(database, auth, session, "阅读区", "阅读和午休。", settings=settings)
    asyncio.run(indexer.tick())
    repo = RunRepository(database, auth)
    accepted, _ = repo.accept(session, "retrieve-one", "阅读", settings)
    run = repo.start(accepted["id"])
    runtime = AgentRuntime(database, auth, run, settings)

    async def execute():
        budget = RunBudget.create(external=5)
        budget.durable_reserve = runtime.repository.reserve_count
        first = await service.search(auth, session, "阅读", budget=budget, run=run, runtime=runtime)
        count = len(supplier.calls)
        second = await service.search(
            auth, session, "阅读", budget=budget, run=run, runtime=runtime
        )
        assert first == second and len(supplier.calls) == count
        assert budget.counts["external"] == 2
        return first

    assert asyncio.run(execute())["sources"]
    settings.rag_rrf_k += 1
    with pytest.raises(AppError) as error:
        asyncio.run(service.search(auth, session, "阅读", run=run, runtime=runtime))
    assert error.value.code == "RAG_CONTEXT_CHANGED"


def test_provider_invalid_vector_failure_is_durable_and_manual_retry_is_new_job(stack, settings):
    database, supplier, _, indexer = stack
    auth, session = setup(database)
    doc = add(database, auth, session, "阅读区", "阅读和午休。", settings=settings)
    supplier.bad_vector = True
    asyncio.run(indexer.tick())
    with database.connect() as connection:
        job = dict(connection.execute("SELECT * FROM knowledge_index_jobs").fetchone())
        assert job["state"] == "failed" and job["error_code"] == "RAG_PROVIDER_RESPONSE"
        assert connection.execute("SELECT COUNT(*) FROM knowledge_embeddings").fetchone()[0] == 0
    supplier.bad_vector = False
    replacement = RetrievalStore(database, auth).enqueue(doc["id"], profile(settings), force=True)
    assert replacement["id"] != job["id"]
    asyncio.run(indexer.tick())
    with database.connect() as connection:
        assert connection.execute("SELECT state FROM knowledge_index_jobs").fetchone()[0] == "ready"


def test_interrupted_sent_index_job_is_not_automatically_paid_again(stack, settings):
    database, supplier, _, indexer = stack
    auth, session = setup(database)
    doc = add(database, auth, session, "阅读区", "阅读。", settings=settings)
    job = indexer.claim()
    call_id = indexer.provider.reserve(auth, "embeddings", 500, job=job)
    indexer.provider.sent(call_id, auth, job=job)
    with database.connect(write=True) as connection:
        connection.execute("UPDATE knowledge_index_jobs SET lease_until=0 WHERE id=?", (job["id"],))
    assert indexer.claim() is None and supplier.calls == []
    with database.connect() as connection:
        assert (
            connection.execute("SELECT error_code FROM knowledge_index_jobs").fetchone()[0]
            == "RAG_RESULT_UNKNOWN"
        )
        assert (
            connection.execute("SELECT input_units FROM retrieval_provider_calls").fetchone()[0]
            == 500
        )
    assert (
        RetrievalStore(database, auth).enqueue(doc["id"], profile(settings), force=True)["id"]
        != job["id"]
    )


def test_shared_supplier_capacity_and_unknown_usage_retains_allocation(stack, settings):
    database, _, _, indexer = stack
    auth, _ = setup(database)
    settings.rag_global_concurrency = 1
    first = indexer.provider.reserve(auth, "embeddings", 300)
    with pytest.raises(AppError) as error:
        RetrievalProvider(database, settings).reserve(auth, "rerank", 200)
    assert error.value.code == "RAG_CAPACITY"
    indexer.provider.sent(first, auth)
    indexer.provider.settle(first, sent=True, code="RAG_USAGE_UNKNOWN")
    with database.connect() as connection:
        row = connection.execute(
            "SELECT state,input_units FROM retrieval_provider_calls"
        ).fetchone()
        assert tuple(row) == ("unknown", 300)
    settings.rag_user_daily_input_limit = 400
    with database.connect(write=True) as connection:
        connection.execute("UPDATE retrieval_provider_calls SET lease_until=0")
    with pytest.raises(AppError) as error:
        indexer.provider.reserve(auth, "embeddings", 101)
    assert error.value.code == "RAG_INPUT_BUDGET"


def test_index_api_owner_only_and_pending_status(client, login, settings):
    alice, bob = login("index-alice"), login("index-bob")
    session = client.post("/api/v1/conversations", headers=alice, json={}).json()["id"]
    doc = client.post(
        "/api/v1/knowledge/documents",
        headers=alice,
        json={
            "title": "资料",
            "content": "资料正文",
            "scope": "session",
            "session_id": session,
        },
    ).json()
    path = f"/api/v1/knowledge/documents/{doc['id']}/index"
    assert client.post(path, headers=bob).status_code == 404
    assert client.post(path, headers=alice).status_code == 503
    settings.rag_api_key = "synthetic-rag-key"
    assert client.post(path, headers=alice).status_code == 202
    listed = client.get(
        "/api/v1/knowledge/documents", params={"session_id": session}, headers=alice
    ).json()
    assert listed[0]["index_status"] == "pending"
    before = client.app.state.database
    with before.connect() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM retrieval_provider_calls").fetchone()[0] == 0
        )


def test_bm25_legacy_backfill_and_rag_without_key_have_no_supplier_calls(client, login):
    headers = login()
    session = client.post("/api/v1/conversations", headers=headers, json={}).json()["id"]
    client.post(
        "/api/v1/knowledge/documents",
        headers=headers,
        json={
            "title": "读书",
            "content": "图书馆阅读区",
            "scope": "session",
            "session_id": session,
        },
    )
    database = client.app.state.database
    with database.connect(write=True) as connection:
        connection.execute("DELETE FROM knowledge_terms")
        connection.execute("DELETE FROM knowledge_lexical_index")
    result = client.post(
        "/api/v1/knowledge/search/details",
        headers=headers,
        json={"session_id": session, "query": "图书馆"},
    ).json()
    assert result["sources"][0]["retrieval_method"] == "lexical"
    assert result["diagnostics"]["fallback_codes"] == ["RAG_NOT_CONFIGURED"]
    with database.connect() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM retrieval_provider_calls").fetchone()[0] == 0
        )
        assert connection.execute("SELECT COUNT(*) FROM knowledge_terms").fetchone()[0] > 0
