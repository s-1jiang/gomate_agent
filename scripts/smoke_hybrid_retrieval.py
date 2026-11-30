"""Installed-image hybrid retrieval smoke; public synthetic notes and simulated HTTP only."""

import argparse
import asyncio
import json
import tempfile
from pathlib import Path

import httpx

from app.core.config import Settings
from app.core.identity import AuthContext
from app.db.database import Database
from app.db.repositories import AuthRepository, ConversationRepository
from app.retrieval.indexing import KnowledgeIndexer
from app.retrieval.provider import RetrievalProvider
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.service import RetrievalService
from app.retrieval.vector import initialize
from app.schemas.knowledge import DocumentCreate
from app.tools.budget import RunBudget
from eval.database import evaluation_database


async def verify(database, settings):
    owner = AuthRepository(database).register("smoke-rag-owner", "synthetic-hash")
    auth = AuthContext(owner["id"], "smoke-rag-owner")
    session = ConversationRepository(database, auth).create("public notes")["id"]
    expected = KnowledgeRepository(database, auth).create(
        DocumentCreate(
            title="Public reading room",
            content="Quiet desks for reading and study.",
            scope="session",
            session_id=session,
        ),
        settings=settings,
    )
    KnowledgeRepository(database, auth).create(
        DocumentCreate(
            title="Public coffee shop",
            content="Coffee and conversation.",
            scope="session",
            session_id=session,
        ),
        settings=settings,
    )
    calls = []

    def respond(request):
        payload = json.loads(request.content)
        calls.append(request.url.path)
        if request.url.path.endswith("embeddings"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": i, "embedding": [1, 0]} for i in range(len(payload["input"]))
                    ],
                    "usage": {"total_tokens": 20},
                },
            )
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": i, "relevance_score": 0.95 if "reading" in text else 0.2}
                    for i, text in enumerate(payload["documents"])
                ],
                "meta": {"tokens": {"input_tokens": 15, "output_tokens": 0}},
            },
        )

    provider = RetrievalProvider(database, settings, transport=httpx.MockTransport(respond))
    indexer = KnowledgeIndexer(database, settings, provider=provider)
    while await indexer.tick():
        pass
    budget = RunBudget.create(external=2)
    result = await RetrievalService(database, settings, provider=provider).search(
        auth,
        session,
        "study space",
        budget=budget,
    )
    assert result["sources"][0]["document_id"] == expected["id"]
    assert result["sources"][0]["label"] == "R1" and result["sources"][0]["rerank_applied"]
    assert (
        result["diagnostics"]["method"] == "hybrid_rrf"
        and not result["diagnostics"]["fallback_codes"]
    )
    assert budget.counts["external"] == 2
    print(
        "PASS: installed image BM25+dense -> RRF -> rerank; source provenance and external budget"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", choices=("sqlite", "postgresql"), default="sqlite")
    parser.add_argument("--native", action="store_true")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="gomate-rag-smoke-") as directory:
        settings = Settings(
            _env_file=None,
            database_url="",
            database_path=Path(directory) / "smoke.db",
            rag_api_key="synthetic-key",
            rag_embedding_dimensions=2,
            rag_vector_backend="pgvector" if options.native else "exact",
            rag_pgvector_approximate=options.native,
        )
        with evaluation_database(settings, options.database) as scoped:
            database = Database.from_settings(scoped)
            try:
                database.migrate()
                if options.native:
                    initialize(database, 2, apply=True, hnsw=True)
                asyncio.run(verify(database, scoped))
            finally:
                database.close()


if __name__ == "__main__":
    main()
