import asyncio
import hashlib
import json
import logging
import time

from pydantic import TypeAdapter

from app.core.errors import AppError
from app.db.repositories import RunRepository, now_iso
from app.retrieval.provider import RetrievalProvider, configured, profile
from app.retrieval.ranking import rrf
from app.retrieval.store import RetrievalStore
from app.runtime.context import Node, fingerprint
from app.tools.budget import RunBudget

logger = logging.getLogger("gomate.retrieval")


def sources_for(rows, method="lexical", metrics=None):
    metrics = metrics or {}
    timestamp = now_iso()
    return [
        {
            "label": f"R{index}",
            "source_kind": "private_knowledge",
            "scope": "session" if row["session_id"] else "user",
            "document_id": row["document_id"],
            "document_version": row["document_version"],
            "chunk_id": row["id"],
            "title": row["title"],
            "source_ref": row["source_ref"],
            "start_line": row["start_line"],
            "end_line": row["end_line"],
            "excerpt": row["text"],
            "content_hash": row["content_hash"],
            "document_hash": row["document_hash"],
            "retrieval_method": method,
            "retrieved_at": timestamp,
            "cited": False,
            "available": True,
            **metrics.get(row["id"], {}),
        }
        for index, row in enumerate(rows, 1)
    ]


class RetrievalService:
    def __init__(self, database, settings, *, provider=None):
        self.database, self.settings = database, settings
        self.provider = provider or RetrievalProvider(database, settings)

    def signature(self):
        settings = self.settings
        return {
            "embedding_profile": profile(settings),
            "mode": settings.rag_mode,
            "configured": configured(settings),
            "rerank": settings.rag_rerank_enabled,
            "rerank_model": settings.rag_rerank_model,
            "backend": settings.rag_vector_backend,
            "approximate": settings.rag_pgvector_approximate,
            "lexical_k": settings.rag_lexical_candidates,
            "dense_k": settings.rag_dense_candidates,
            "rrf_k": settings.rag_rrf_k,
            "rerank_k": settings.rag_rerank_candidates,
            "cosine": settings.rag_min_cosine,
            "rerank_threshold": settings.rag_min_rerank_score,
        }

    def bind(self, auth, run, digest):
        with self.database.connect(write=True) as connection:
            row = RunRepository(self.database, auth)._active(
                connection, run["id"], run["fencing_token"]
            )
            if row is None:
                raise AppError("CANCELLED", "任务已取消或过期", 409)
            if row["retrieval_context_hash"] and row["retrieval_context_hash"] != digest:
                raise AppError("RAG_CONTEXT_CHANGED", "检索配置已变化，请重新提问", 409)
            connection.execute(
                "UPDATE runs SET retrieval_context_hash=? WHERE id=?", (digest, run["id"])
            )

    def record(self, auth, run, diagnostics):
        with self.database.connect(write=True) as connection:
            if RunRepository(self.database, auth)._active(
                connection, run["id"], run["fencing_token"]
            ):
                connection.execute(
                    "UPDATE runs SET retrieval_diagnostics_json=? WHERE id=?",
                    (json.dumps(diagnostics), run["id"]),
                )

    async def search(
        self, auth, session_id, query, limit=5, *, budget=None, run=None, runtime=None
    ):
        if not 1 <= limit <= 5:
            raise AppError("INVALID_ARGUMENT", "检索数量应在 1 到 5 之间", 422)
        budget = budget or RunBudget.create(timeout=35, tool=1, external=2, llm=0)
        store = RetrievalStore(self.database, auth)
        # Recheck ownership even when replaying a completed private-retrieval checkpoint.
        await asyncio.to_thread(store.authorize, session_id)
        payload = {
            "query_hash": hashlib.sha256(query.encode()).hexdigest(),
            "session": session_id,
            "limit": limit,
            **self.signature(),
        }
        if run:
            await asyncio.to_thread(self.bind, auth, run, fingerprint(payload))

        async def execute():
            await budget.reserve("tool")
            return await self._search(store, auth, session_id, query, limit, budget, run)

        result = (
            await runtime.tool(
                Node("supervisor", "private_retrieval"), payload, execute, TypeAdapter(dict)
            )
            if runtime
            else await execute()
        )
        rows = await asyncio.to_thread(
            store.authorize, session_id, [source["chunk_id"] for source in result["sources"]]
        )
        current = {row["id"]: row for row in rows}
        for source in result["sources"]:
            row = current[source["chunk_id"]]
            if (
                row["content_hash"] != source["content_hash"]
                or row["document_hash"] != source["document_hash"]
            ):
                raise AppError("RAG_CONTEXT_CHANGED", "资料已变化，请重新提问", 409)
        budget.remaining()
        if run:
            await asyncio.to_thread(self.record, auth, run, result["diagnostics"])
        return result

    async def _search(self, store, auth, session_id, query, limit, budget, run):
        settings = self.settings
        started = time.monotonic()
        lexical = await asyncio.to_thread(
            store.lexical, session_id, query, settings.rag_lexical_candidates
        )
        budget.remaining()
        total, indexed = await asyncio.to_thread(store.vector_count, session_id, profile(settings))
        diagnostics = {
            "method": "lexical",
            "lexical_algorithm": "bm25",
            "dense_state": "disabled",
            "total_chunks": total,
            "indexed_chunks": indexed,
            "lexical_candidates": len(lexical),
            "dense_candidates": 0,
            "rrf_k": settings.rag_rrf_k,
            "rerank_applied": False,
            "fallback_codes": [],
        }
        dense = []
        if configured(settings) and total:
            diagnostics["dense_state"] = (
                "ready" if indexed == total else "partial" if indexed else "not_indexed"
            )
            if indexed:
                try:
                    await asyncio.to_thread(store.authorize, session_id)
                    vectors = await self.provider.embed(auth, [query], budget=budget, run=run)
                    dense = await asyncio.to_thread(
                        store.dense, session_id, vectors[0], settings, profile(settings)
                    )
                except AppError as exc:
                    self.fallback(exc, diagnostics)
                    diagnostics["dense_state"] = "failed"
        elif settings.rag_mode == "hybrid" and total:
            diagnostics["fallback_codes"].append("RAG_NOT_CONFIGURED")
        diagnostics["dense_candidates"] = len(dense)
        method = (
            "hybrid_rrf"
            if configured(settings) and indexed and diagnostics["dense_state"] != "failed"
            else "lexical"
        )
        rankings = [[item[0] for item in lexical], [item[0] for item in dense]]
        fused = rrf(rankings, k=settings.rag_rrf_k)
        window = fused[: settings.rag_rerank_candidates]
        ids = [item[0] for item in window]
        rows = await asyncio.to_thread(store.authorize, session_id, ids)
        metrics = {item: {"rrf_score": score, "rerank_applied": False} for item, score in window}
        for name, ranking in (("lexical", lexical), ("dense", dense)):
            for rank, (chunk_id, score) in enumerate(ranking, 1):
                if chunk_id in metrics:
                    metrics[chunk_id].update({name + "_rank": rank, name + "_score": score})
        supplier_blocked = set(diagnostics["fallback_codes"]) & {
            "RAG_PROVIDER_AUTH",
            "RAG_PROVIDER_QUOTA",
            "RAG_CAPACITY",
            "RAG_RATE_LIMITED",
            "RAG_INPUT_BUDGET",
            "RAG_USAGE_OVERRUN",
        }
        if rows and configured(settings) and settings.rag_rerank_enabled and not supplier_blocked:
            try:
                # Only authorized text leaves the service; remote results are reauthorized.
                reranked = await self.provider.rerank(
                    auth,
                    query,
                    [row["title"] + "\n" + row["text"] for row in rows],
                    budget=budget,
                    run=run,
                )
                for index, score in reranked:
                    metrics[rows[index]["id"]].update(rerank_score=score, rerank_applied=True)
                rows = [
                    rows[index]
                    for index, score in reranked
                    if score >= settings.rag_min_rerank_score
                ]
                diagnostics["rerank_applied"] = True
            except AppError as exc:
                self.fallback(exc, diagnostics)
        budget.remaining()
        diagnostics.update(
            method=method,
            returned_chunks=min(limit, len(rows)),
            duration_ms=max(0, (time.monotonic() - started) * 1000),
        )
        if diagnostics["fallback_codes"]:
            logger.info("retrieval_fallback codes=%s", ",".join(diagnostics["fallback_codes"]))
        return {"sources": sources_for(rows[:limit], method, metrics), "diagnostics": diagnostics}

    @staticmethod
    def fallback(exc, diagnostics):
        if not exc.code.startswith("RAG_") or exc.code == "RAG_CONTEXT_CHANGED":
            raise exc
        diagnostics["fallback_codes"].append(exc.code)
