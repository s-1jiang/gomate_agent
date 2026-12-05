"""Durable, fenced document-embedding jobs; each successful batch commits independently."""

import asyncio
import json
import logging
import time

from app.core.errors import AppError
from app.core.identity import AuthContext
from app.db.postgres import for_update, lock_resource
from app.retrieval.provider import RetrievalProvider, configured, profile
from app.retrieval.summaries import backfill_summary

logger = logging.getLogger("gomate.retrieval.index")


class KnowledgeIndexer:
    def __init__(self, database, settings, *, provider=None):
        self.database, self.settings = database, settings
        self.provider = provider or RetrievalProvider(database, settings)
        self.task = None
        self._index_enabled = False

    def start(self):
        if self.task is None:
            self._index_enabled = configured(self.settings)
            self.task = asyncio.create_task(self.loop())

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def loop(self):
        while True:
            try:
                summarized = await asyncio.to_thread(backfill_summary, self.database)
                indexed = await self.tick() if self._index_enabled else False
                worked = summarized or indexed
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("knowledge_index_maintenance_failed")
                worked = False
            await asyncio.sleep(0.1 if worked else 2)

    def claim(self):
        now = time.time()
        with self.database.connect(write=True) as connection:
            lock_resource(connection, "gomate-knowledge-index-claim")
            row = connection.execute(
                for_update(
                    connection,
                    "SELECT j.* FROM knowledge_index_jobs j JOIN knowledge_documents d "
                    "ON d.id=j.document_id AND d.user_id=j.user_id WHERE d.deleted_at IS NULL "
                    "AND j.profile=? AND j.next_attempt_at<=? AND (j.state='pending' "
                    "OR (j.state='running' AND j.lease_until<?)) "
                    "ORDER BY j.updated_at,j.id LIMIT 1",
                    of="j",
                    skip_locked=True,
                ),
                (profile(self.settings), now, now),
            ).fetchone()
            if not row:
                return None
            job = dict(row)
            lock_resource(connection, "gomate-retrieval-provider")
            unknown = connection.execute(
                "SELECT 1 FROM retrieval_provider_calls WHERE job_id=? AND (state='sent' "
                "OR (state='unknown' AND error_code<>'RAG_USAGE_UNKNOWN')) LIMIT 1",
                (job["id"],),
            ).fetchone()
            if unknown:
                connection.execute(
                    "UPDATE retrieval_provider_calls SET state='unknown',"
                    "error_code='RAG_RESULT_UNKNOWN' "
                    "WHERE job_id=? AND state='sent'",
                    (job["id"],),
                )
                connection.execute(
                    "UPDATE knowledge_index_jobs SET state='failed',"
                    "error_code='RAG_RESULT_UNKNOWN',"
                    "lease_until=0,updated_at=? WHERE id=?",
                    (now, job["id"]),
                )
                return None
            connection.execute(
                "UPDATE retrieval_provider_calls SET state='released',input_units=0,lease_until=0 "
                "WHERE job_id=? AND state='reserved' AND lease_until<?",
                (job["id"], now),
            )
            job.update(fencing_token=job["fencing_token"] + 1, attempts=job["attempts"] + 1)
            connection.execute(
                "UPDATE knowledge_index_jobs SET state='running',fencing_token=?,attempts=?,"
                "lease_until=?,updated_at=? WHERE id=?",
                (
                    job["fencing_token"],
                    job["attempts"],
                    now + self.settings.rag_timeout_seconds + 20,
                    now,
                    job["id"],
                ),
            )
            return job

    def batch(self, job):
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT c.*,d.title FROM knowledge_chunks c JOIN knowledge_documents d "
                "ON d.id=c.document_id AND d.user_id=c.user_id LEFT JOIN knowledge_embeddings e "
                "ON e.chunk_id=c.id AND e.user_id=c.user_id AND e.profile=? AND "
                "e.content_hash=c.content_hash "
                "WHERE d.id=? AND d.user_id=? AND d.deleted_at IS NULL AND e.chunk_id IS NULL "
                "ORDER BY c.start_line,c.id LIMIT ?",
                (
                    job["profile"],
                    job["document_id"],
                    job["user_id"],
                    self.settings.rag_embedding_batch_size,
                ),
            ).fetchall()
            if self.settings.rag_vector_backend == "pgvector":
                if (
                    self.database.dialect != "postgresql"
                    or not connection.execute(
                        "SELECT 1 FROM information_schema.columns WHERE "
                        "table_schema=current_schema() "
                        "AND table_name='knowledge_embeddings' AND column_name='embedding'"
                    ).fetchone()
                ):
                    raise AppError("RAG_VECTOR_UNAVAILABLE", "向量索引尚未初始化", 503)
        return [dict(row) for row in rows]

    def save(self, job, rows, vectors):
        now = time.time()
        with self.database.connect(write=True) as connection:
            lock_resource(connection, "knowledge:" + job["user_id"])
            current = connection.execute(
                for_update(
                    connection,
                    "SELECT j.* FROM knowledge_index_jobs j JOIN knowledge_documents d "
                    "ON j.document_id=d.id AND j.user_id=d.user_id "
                    "WHERE j.id=? AND d.deleted_at IS NULL",
                    of="j",
                ),
                (job["id"],),
            ).fetchone()
            if (
                not current
                or current["fencing_token"] != job["fencing_token"]
                or current["state"] != "running"
                or current["lease_until"] < now
            ):
                raise AppError("RAG_JOB_CHANGED", "资料处理状态已变化", 409)
            for row, vector in zip(rows, vectors, strict=True):
                present = connection.execute(
                    "SELECT 1 FROM knowledge_chunks WHERE id=? AND user_id=? AND content_hash=?",
                    (row["id"], job["user_id"], row["content_hash"]),
                ).fetchone()
                if not present:
                    raise AppError("RAG_CONTEXT_CHANGED", "资料已变化", 409)
                encoded = json.dumps(vector, separators=(",", ":"))
                native = self.settings.rag_vector_backend == "pgvector"
                connection.execute(
                    "INSERT INTO knowledge_embeddings(chunk_id,user_id,profile,"
                    "dimensions,content_hash,embedding_json"
                    + (",embedding" if native else "")
                    + ") VALUES (?,?,?,?,?,?"
                    + (",?::public.vector" if native else "")
                    + ") ON CONFLICT(chunk_id,profile) DO UPDATE SET "
                    "dimensions=excluded.dimensions,"
                    "content_hash=excluded.content_hash,embedding_json=excluded.embedding_json"
                    + (",embedding=excluded.embedding" if native else ""),
                    (
                        row["id"],
                        job["user_id"],
                        job["profile"],
                        self.settings.rag_embedding_dimensions,
                        row["content_hash"],
                        encoded,
                        *([encoded] if native else []),
                    ),
                )
            remaining = connection.execute(
                "SELECT 1 FROM knowledge_chunks c LEFT JOIN knowledge_embeddings e ON "
                "c.id=e.chunk_id "
                "AND c.user_id=e.user_id AND e.profile=? AND e.content_hash=c.content_hash "
                "WHERE c.document_id=? AND c.user_id=? AND e.chunk_id IS NULL LIMIT 1",
                (job["profile"], job["document_id"], job["user_id"]),
            ).fetchone()
            connection.execute(
                "UPDATE knowledge_index_jobs SET state=?,attempts=0,lease_until=0,"
                "error_code=NULL,updated_at=? "
                "WHERE id=? AND fencing_token=?",
                ("pending" if remaining else "ready", now, job["id"], job["fencing_token"]),
            )

    def fail(self, job, code):
        retryable = (
            code in {"RAG_CAPACITY", "RAG_RATE_LIMITED", "DATABASE_BUSY", "DATABASE_UNAVAILABLE"}
            and job["attempts"] < 3
        )
        with self.database.connect(write=True) as connection:
            connection.execute(
                "UPDATE knowledge_index_jobs SET state=?,error_code=?,lease_until=0,"
                "next_attempt_at=?,"
                "updated_at=? WHERE id=? AND fencing_token=? AND state='running'",
                (
                    "pending" if retryable else "failed",
                    code,
                    time.time() + min(60, 5 * job["attempts"]),
                    time.time(),
                    job["id"],
                    job["fencing_token"],
                ),
            )

    async def tick(self):
        if not configured(self.settings):
            return False
        job = await asyncio.to_thread(self.claim)
        if not job:
            return False
        try:
            rows = await asyncio.to_thread(self.batch, job)
            vectors = (
                await self.provider.embed(
                    AuthContext(job["user_id"], "index-worker"),
                    [row["title"] + "\n" + row["text"] for row in rows],
                    job=job,
                )
                if rows
                else []
            )
            await asyncio.to_thread(self.save, job, rows, vectors)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code = exc.code if isinstance(exc, AppError) else "RAG_INDEX_FAILED"
            await asyncio.to_thread(self.fail, job, code)
            logger.warning("knowledge_index_failed code=%s", code)
        return True
