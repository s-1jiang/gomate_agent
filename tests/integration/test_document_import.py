import asyncio
import json
from urllib.parse import quote

import httpx
import pytest

from app.retrieval.indexing import KnowledgeIndexer
from app.retrieval.provider import RetrievalProvider
from app.retrieval.service import RetrievalService

PATH = "/api/v1/knowledge/documents/parse"


def upload(client, auth, data, name="旅行笔记.docx", **kwargs):
    return client.post(
        PATH,
        content=data,
        headers={
            **auth,
            "X-Document-Filename": quote(name),
            "Content-Type": (
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            ),
        },
        **kwargs,
    )


def test_preview_is_authenticated_and_does_not_create_knowledge(client, login, docx_file):
    assert upload(client, {}, docx_file()).status_code == 401
    preview = upload(client, login(), docx_file())
    assert preview.status_code == 200
    assert preview.json() == {
        "title": "旅行笔记.docx",
        "source_ref": "旅行笔记.docx",
        "content": "Word knowledge",
    }
    with client.app.state.database.connect() as connection:
        for table in ("knowledge_documents", "knowledge_chunks", "knowledge_index_jobs"):
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_word_enters_persistent_vector_index_and_owner_scoped_search(
    client,
    login,
    settings,
    docx_file,
):
    alice = login()
    session = client.post("/api/v1/conversations", headers=alice, json={}).json()["id"]
    body = "<w:p><w:r><w:t>参观博物馆需要提前预约。</w:t></w:r></w:p>"
    preview = upload(client, alice, docx_file(body)).json()
    settings.rag_api_key = "synthetic-test-key"
    settings.rag_embedding_dimensions = 2
    calls = []

    def supplier(request):
        calls.append(request.url.path)
        payload = json.loads(request.content)
        if request.url.path.endswith("embeddings"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": i, "embedding": [1, 0]} for i, _ in enumerate(payload["input"])
                    ],
                    "usage": {"total_tokens": 8},
                },
            )
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": i, "relevance_score": 0.9} for i, _ in enumerate(payload["documents"])
                ],
                "usage": {"total_tokens": 5},
            },
        )

    database = client.app.state.database
    provider = RetrievalProvider(database, settings, transport=httpx.MockTransport(supplier))
    added = client.post(
        "/api/v1/knowledge/documents",
        headers=alice,
        json={
            **preview,
            "scope": "session",
            "session_id": session,
        },
    )
    assert added.status_code == 201
    assert added.json()["index_status"] == "pending"
    assert asyncio.run(KnowledgeIndexer(database, settings, provider=provider).tick())
    with database.connect() as connection:
        row = connection.execute(
            "SELECT dimensions,embedding_json FROM knowledge_embeddings"
        ).fetchone()
        assert row["dimensions"] == 2 and json.loads(row["embedding_json"]) == [1.0, 0.0]
        assert connection.execute("SELECT state FROM knowledge_index_jobs").fetchone()[0] == "ready"

    client.app.state.retrieval = RetrievalService(database, settings, provider=provider)
    result = client.post(
        "/api/v1/knowledge/search/details",
        headers=alice,
        json={
            "session_id": session,
            "query": "入馆要预先登记吗？",
        },
    )
    assert result.status_code == 200
    assert result.json()["diagnostics"]["method"] == "hybrid_rrf"
    assert result.json()["diagnostics"]["rerank_applied"]
    source = result.json()["sources"][0]
    assert source["source_ref"] == "旅行笔记.docx"
    assert source["excerpt"] == preview["content"]
    assert source["start_line"] == source["end_line"] == 1
    prior_calls = len(calls)
    bob = login("bob")
    forbidden = client.post(
        "/api/v1/knowledge/search/details",
        headers=bob,
        json={
            "session_id": session,
            "query": "入馆",
        },
    )
    assert forbidden.status_code == 404 and len(calls) == prior_calls
    other = client.post("/api/v1/conversations", headers=alice, json={}).json()["id"]
    assert (
        client.post(
            "/api/v1/knowledge/search",
            headers=alice,
            json={
                "session_id": other,
                "query": "入馆",
            },
        ).json()
        == []
    )


@pytest.mark.parametrize(
    "data,name,status,code",
    [
        (b"corrupt", "bad.docx", 400, "DOCUMENT_INVALID"),
        (b"old", "old.doc", 415, "DOCUMENT_FORMAT"),
        (b"huge" * 1_250_001, "large.docx", 413, "DOCUMENT_TOO_LARGE"),
    ],
    ids=["corrupt", "legacy_doc", "file_too_large"],
)
def test_errors_do_not_create_partial_documents(client, login, data, name, status, code):
    response = upload(client, login(), data, name)
    assert response.status_code == status and response.json()["error"]["code"] == code
    assert response.json()["error"]["category"] == "input"
    assert response.json()["error"]["origin"] == "client"
    with client.app.state.database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM knowledge_documents").fetchone()[0] == 0


def test_parse_rate_limit_is_separate_from_confirmed_import(client, login, settings, docx_file):
    auth = login()
    settings.knowledge_requests_per_user = 1
    preview = upload(client, auth, docx_file())
    assert preview.status_code == 200
    rejected = upload(client, auth, docx_file())
    assert rejected.status_code == 429 and int(rejected.headers["Retry-After"]) > 0
    assert (
        client.post(
            "/api/v1/knowledge/documents",
            headers=auth,
            json={
                **preview.json(),
                "scope": "user",
                "session_id": None,
            },
        ).status_code
        == 201
    )


def test_cookie_authenticated_parse_requires_browser_header(client, docx_file):
    credentials = {"username": "cookie-reader", "password": "test-password-12345"}
    assert client.post("/api/v1/auth/register", json=credentials).status_code == 201
    assert (
        client.post("/api/v1/auth/login", json={**credentials, "remember_me": True}).status_code
        == 200
    )
    assert upload(client, {}, docx_file()).status_code == 403
    assert upload(client, {"X-GoMate-Request": "web"}, docx_file()).status_code == 200
