"""Document-level retrieval benchmark on public synthetic notes; never uses existing knowledge."""

import argparse
import asyncio
import hashlib
import json
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from app.core.config import Settings
from app.core.errors import AppError
from app.core.identity import AuthContext
from app.db.database import Database
from app.db.repositories import AuthRepository, ConversationRepository
from app.retrieval.indexing import KnowledgeIndexer
from app.retrieval.provider import configured
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.service import RetrievalService
from app.schemas.knowledge import DocumentCreate
from eval.database import evaluation_database
from eval.runner import code_identity

ROOT = Path(__file__).resolve().parents[1]


def metrics(ranking, relevant, k):
    selected = list(dict.fromkeys(ranking))[:k]
    relevant = set(relevant)
    hits = set(selected) & relevant
    first = next((rank for rank, item in enumerate(selected, 1) if item in relevant), None)
    return {
        "hit_at_k": int(bool(hits)),
        "recall_at_k": len(hits) / len(relevant) if relevant else 0,
        "reciprocal_rank": 1 / first if first else 0,
    }


async def evaluate(database, settings, dataset, k):
    user = AuthRepository(database).register("retrieval-benchmark", "synthetic-hash")
    auth = AuthContext(user["id"], "retrieval-benchmark")
    session = ConversationRepository(database, auth).create("public retrieval benchmark")["id"]
    ids = {}
    for document in dataset["documents"]:
        item = KnowledgeRepository(database, auth).create(
            DocumentCreate(
                title=document["title"],
                source_ref="benchmark:" + document["id"],
                content=document["content"],
                scope="session",
                session_id=session,
            ),
            settings=settings,
        )
        ids[item["id"]] = document["id"]
    if configured(settings):
        indexer = KnowledgeIndexer(database, settings)
        for _ in range(len(dataset["documents"]) * 2):
            if not await indexer.tick():
                break
        with database.connect() as connection:
            if connection.execute(
                "SELECT COUNT(*) FROM knowledge_index_jobs WHERE state<>'ready'"
            ).fetchone()[0]:
                raise AppError("RAG_INDEX_FAILED", "评测资料未全部完成索引", 503)
    service = RetrievalService(database, settings)
    results = []
    for case in dataset["queries"]:
        result = await service.search(auth, session, case["query"], limit=k)
        ranking = list(dict.fromkeys(ids[source["document_id"]] for source in result["sources"]))
        results.append(
            {
                "id": case["id"],
                "ranking": ranking,
                "relevant": case["relevant"],
                **metrics(ranking, case["relevant"], k),
                "diagnostics": result["diagnostics"],
            }
        )
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("lexical", "hybrid"), default="lexical")
    parser.add_argument("--database", choices=("sqlite", "postgresql"), default="sqlite")
    parser.add_argument("--k", type=int, default=3, choices=range(1, 6))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--output-dir", type=Path)
    options = parser.parse_args()
    path = ROOT / "eval/retrieval/cases.json"
    raw = path.read_bytes()
    dataset = json.loads(raw)
    if options.limit is not None:
        if options.limit < 1:
            parser.error("limit must be positive")
        dataset["queries"] = dataset["queries"][: options.limit]
    settings = Settings(_env_file=None) if options.mode == "lexical" else Settings()
    if options.mode == "hybrid" and not configured(settings):
        parser.error("hybrid mode requires RAG_API_KEY and RAG_MODE=hybrid")
    if options.mode == "lexical":
        settings.rag_mode = "lexical"
        settings.rag_api_key = ""
    with tempfile.TemporaryDirectory(prefix="gomate-retrieval-") as folder:
        settings.database_path = Path(folder) / "benchmark.db"
        # Live provider configuration never grants access to the application database.
        settings.database_url = ""
        with evaluation_database(settings, options.database) as scoped:
            database = Database.from_settings(scoped)
            try:
                database.migrate()
                if scoped.rag_vector_backend == "pgvector" and options.mode == "hybrid":
                    from app.retrieval.vector import initialize

                    initialize(
                        database,
                        scoped.rag_embedding_dimensions,
                        apply=True,
                        hnsw=scoped.rag_pgvector_approximate,
                    )
                results = asyncio.run(evaluate(database, scoped, dataset, options.k))
            except AppError as error:
                print(json.dumps({"error": error.code}))
                return 1
            finally:
                database.close()
    report = {
        "dataset_version": dataset["version"],
        "dataset_sha256": hashlib.sha256(raw).hexdigest(),
        "created_at": datetime.now(UTC).isoformat(),
        "mode": options.mode,
        "database": options.database,
        "k": options.k,
        "embedding_model": settings.rag_embedding_model if options.mode == "hybrid" else None,
        "rerank_model": settings.rag_rerank_model
        if options.mode == "hybrid" and settings.rag_rerank_enabled
        else None,
        **code_identity(),
        "results": results,
        "execution": {
            "hybrid_queries": sum(row["diagnostics"]["method"] == "hybrid_rrf" for row in results),
            "reranked_queries": sum(row["diagnostics"]["rerank_applied"] for row in results),
            "fallback_queries": sum(bool(row["diagnostics"]["fallback_codes"]) for row in results),
        },
        "summary": {
            name: sum(row[name] for row in results) / len(results)
            for name in ("hit_at_k", "recall_at_k", "reciprocal_rank")
        },
    }
    output = options.output_dir or ROOT / "eval/reports" / datetime.now(UTC).strftime(
        "retrieval-%Y%m%dT%H%M%S"
    )
    output.mkdir(parents=True, exist_ok=True)
    (output / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "mode": options.mode,
                "queries": len(results),
                "summary": report["summary"],
                "report": str(output),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
