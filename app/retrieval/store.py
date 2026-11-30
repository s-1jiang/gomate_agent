import json
import time
from uuid import uuid4

from app.core.errors import AppError, not_found
from app.db.postgres import for_update, lock_resource
from app.db.repositories import require_conversation
from app.retrieval.ranking import TOKENIZER_VERSION, bm25, normalize, terms

VISIBLE = "d.user_id=? AND d.deleted_at IS NULL AND (d.session_id IS NULL OR d.session_id=?)"
JOINED = (
    " FROM knowledge_chunks c JOIN knowledge_documents d "
    "ON c.document_id=d.id AND c.user_id=d.user_id "
)
FIELDS = "c.*,d.title,d.source_ref,d.session_id,d.document_version,d.content_hash AS document_hash"


def index_chunk(connection, row):
    counts = terms(row["title"] + "\n" + row["text"])
    connection.execute(
        "DELETE FROM knowledge_terms WHERE user_id=? AND chunk_id=?", (row["user_id"], row["id"])
    )
    connection.executemany(
        "INSERT INTO knowledge_terms(user_id,chunk_id,term,frequency) VALUES (?,?,?,?)",
        [(row["user_id"], row["id"], term, count) for term, count in counts.items()],
    )
    connection.execute(
        "INSERT INTO knowledge_lexical_index(chunk_id,user_id,content_hash,"
        "tokenizer_version,token_count) "
        "VALUES (?,?,?,?,?) ON CONFLICT(chunk_id) DO UPDATE SET content_hash=excluded.content_hash,"
        "tokenizer_version=excluded.tokenizer_version,token_count=excluded.token_count",
        (row["id"], row["user_id"], row["content_hash"], TOKENIZER_VERSION, sum(counts.values())),
    )


class RetrievalStore:
    def __init__(self, database, auth):
        self.database, self.auth = database, auth

    def ensure_lexical(self, session_id):
        # Legacy chunks are indexed once, in short batches; no supplier calls in a transaction.
        with self.database.connect() as connection:
            require_conversation(connection, self.auth, session_id)
            missing = connection.execute(
                "SELECT 1" + JOINED + "LEFT JOIN knowledge_lexical_index i "
                "ON i.chunk_id=c.id AND i.user_id=c.user_id WHERE "
                + VISIBLE
                + " AND (i.chunk_id IS NULL OR i.content_hash<>c.content_hash "
                "OR i.tokenizer_version<>?) LIMIT 1",
                (self.auth.user_id, session_id, TOKENIZER_VERSION),
            ).fetchone()
        if not missing:
            return
        while True:
            with self.database.connect(write=True) as connection:
                lock_resource(connection, "knowledge:" + self.auth.user_id)
                require_conversation(connection, self.auth, session_id)
                rows = connection.execute(
                    "SELECT c.*,d.title" + JOINED + "LEFT JOIN knowledge_lexical_index i "
                    "ON i.chunk_id=c.id AND i.user_id=c.user_id "
                    "WHERE "
                    + VISIBLE
                    + " AND (i.chunk_id IS NULL OR i.content_hash<>c.content_hash "
                    "OR i.tokenizer_version<>?) ORDER BY c.id LIMIT 64",
                    (self.auth.user_id, session_id, TOKENIZER_VERSION),
                ).fetchall()
                for row in rows:
                    index_chunk(connection, dict(row))
            if len(rows) < 64:
                return

    def authorize(self, session_id, ids=None):
        with self.database.connect() as connection:
            require_conversation(connection, self.auth, session_id)
            if ids is None:
                return
            if not ids:
                return []
            marks = ",".join("?" for _ in ids)
            rows = connection.execute(
                "SELECT " + FIELDS + JOINED + "WHERE " + VISIBLE + " AND c.id IN (" + marks + ")",
                (self.auth.user_id, session_id, *ids),
            ).fetchall()
        found = {row["id"]: dict(row) for row in rows}
        if set(ids) != set(found):
            raise AppError("RAG_CONTEXT_CHANGED", "资料已变化，请重新提问", 409)
        return [found[item] for item in ids]

    def lexical(self, session_id, query, limit):
        self.ensure_lexical(session_id)
        wanted = [term for term, _ in terms(query).most_common(256)]
        if not wanted:
            return []
        marks = ",".join("?" for _ in wanted)
        with self.database.connect() as connection:
            require_conversation(connection, self.auth, session_id)
            lengths = dict(
                connection.execute(
                    "SELECT c.id,i.token_count"
                    + JOINED
                    + "JOIN knowledge_lexical_index i ON i.chunk_id=c.id AND i.user_id=c.user_id "
                    "WHERE " + VISIBLE,
                    (self.auth.user_id, session_id),
                ).fetchall()
            )
            postings = connection.execute(
                "SELECT t.chunk_id,t.term,t.frequency FROM knowledge_terms t "
                "JOIN knowledge_chunks c ON c.id=t.chunk_id AND c.user_id=t.user_id "
                "JOIN knowledge_documents d ON d.id=c.document_id AND d.user_id=c.user_id "
                "WHERE " + VISIBLE + " AND t.term IN (" + marks + ")",
                (self.auth.user_id, session_id, *wanted),
            ).fetchall()
        return bm25([tuple(row) for row in postings], lengths, wanted)[:limit]

    def vector_count(self, session_id, profile):
        with self.database.connect() as connection:
            require_conversation(connection, self.auth, session_id)
            total = connection.execute(
                "SELECT COUNT(*)" + JOINED + "WHERE " + VISIBLE,
                (self.auth.user_id, session_id),
            ).fetchone()[0]
            indexed = connection.execute(
                "SELECT COUNT(*)"
                + JOINED
                + "JOIN knowledge_embeddings e ON e.chunk_id=c.id AND e.user_id=c.user_id "
                "AND e.content_hash=c.content_hash AND e.profile=? WHERE " + VISIBLE,
                (profile, self.auth.user_id, session_id),
            ).fetchone()[0]
        return total, indexed

    def dense(self, session_id, vector, settings, profile):
        if settings.rag_vector_backend == "pgvector":
            return self.native_dense(session_id, vector, settings, profile)
        total, indexed = self.vector_count(session_id, profile)
        if indexed > settings.rag_exact_vector_limit:
            raise AppError("RAG_VECTOR_CAPACITY", "资料较多，请配置向量索引", 503)
        with self.database.connect() as connection:
            require_conversation(connection, self.auth, session_id)
            rows = connection.execute(
                "SELECT c.id,e.embedding_json,e.dimensions"
                + JOINED
                + "JOIN knowledge_embeddings e ON e.chunk_id=c.id AND e.user_id=c.user_id "
                "AND e.content_hash=c.content_hash AND e.profile=? WHERE " + VISIBLE,
                (profile, self.auth.user_id, session_id),
            ).fetchall()
        scored = []
        for row in rows:
            try:
                if row["dimensions"] != settings.rag_embedding_dimensions:
                    raise ValueError
                values = normalize(json.loads(row["embedding_json"]), row["dimensions"])
                score = sum(left * right for left, right in zip(vector, values, strict=True))
            except (ValueError, TypeError, json.JSONDecodeError):
                raise AppError("RAG_INDEX_INVALID", "资料索引需要更新", 503) from None
            if score >= settings.rag_min_cosine:
                scored.append((row["id"], score))
        return sorted(scored, key=lambda item: (-item[1], item[0]))[: settings.rag_dense_candidates]

    def native_dense(self, session_id, vector, settings, profile):
        if self.database.dialect != "postgresql":
            raise AppError("RAG_VECTOR_UNAVAILABLE", "当前数据库未配置向量索引", 503)
        with self.database.connect() as connection:
            require_conversation(connection, self.auth, session_id)
            present = connection.execute(
                "SELECT 1 FROM information_schema.columns WHERE table_schema=current_schema() "
                "AND table_name='knowledge_embeddings' AND column_name='embedding'"
            ).fetchone()
            if not present:
                raise AppError("RAG_VECTOR_UNAVAILABLE", "向量索引尚未初始化", 503)
            joined = (
                JOINED + "JOIN knowledge_embeddings e ON e.chunk_id=c.id "
                "AND e.user_id=c.user_id AND e.content_hash=c.content_hash AND e.profile=? "
                "WHERE " + VISIBLE
            )
            encoded = json.dumps(vector)
            if settings.rag_pgvector_approximate:
                # Integer type modifiers are server configuration, never user SQL.
                dimension = int(settings.rag_embedding_dimensions)
                cast = f"public.vector({dimension})"
                connection.execute("SET LOCAL hnsw.iterative_scan = 'strict_order'")
                rows = connection.execute(
                    f"SELECT c.id,1-(e.embedding::{cast} OPERATOR(public.<=>) ?::{cast}) AS score"
                    + joined
                    + f" AND e.dimensions={dimension} AND e.embedding IS NOT NULL "
                    + f"ORDER BY e.embedding::{cast} OPERATOR(public.<=>) ?::{cast} LIMIT ?",
                    (
                        encoded,
                        profile,
                        self.auth.user_id,
                        session_id,
                        encoded,
                        settings.rag_dense_candidates,
                    ),
                ).fetchall()
            else:
                # Exact ranking operates on a materialized, authorized set.
                rows = connection.execute(
                    "WITH authorized AS MATERIALIZED (SELECT c.id,e.embedding"
                    + joined
                    + " AND e.dimensions=? AND e.embedding IS NOT NULL) "
                    "SELECT id,1-(embedding OPERATOR(public.<=>) ?::public.vector) AS score "
                    "FROM authorized ORDER BY embedding "
                    "OPERATOR(public.<=>) ?::public.vector,id LIMIT ?",
                    (
                        profile,
                        self.auth.user_id,
                        session_id,
                        settings.rag_embedding_dimensions,
                        encoded,
                        encoded,
                        settings.rag_dense_candidates,
                    ),
                ).fetchall()
        return sorted(
            [
                (row["id"], max(-1.0, min(1.0, row["score"])))
                for row in rows
                if row["score"] >= settings.rag_min_cosine
            ],
            key=lambda item: (-item[1], item[0]),
        )

    def enqueue(self, document_id, profile, *, force=False):
        now = time.time()
        with self.database.connect(write=True) as connection:
            lock_resource(connection, "knowledge:" + self.auth.user_id)
            document = connection.execute(
                "SELECT id FROM knowledge_documents "
                "WHERE id=? AND user_id=? AND deleted_at IS NULL",
                (document_id, self.auth.user_id),
            ).fetchone()
            if not document:
                raise not_found()
            previous = connection.execute(
                for_update(
                    connection,
                    "SELECT * FROM knowledge_index_jobs WHERE document_id=? AND profile=?",
                ),
                (document_id, profile),
            ).fetchone()
            if previous:
                if previous["state"] in {"pending", "running"}:
                    return dict(previous)
                if previous["state"] == "ready" and not force:
                    return dict(previous)
                # An explicit retry starts a new fenced job. The old supplier debit is retained.
                connection.execute("DELETE FROM knowledge_index_jobs WHERE id=?", (previous["id"],))
                if force:
                    connection.execute(
                        "DELETE FROM knowledge_embeddings WHERE user_id=? AND profile=? "
                        "AND chunk_id IN "
                        "(SELECT id FROM knowledge_chunks WHERE user_id=? AND document_id=?)",
                        (self.auth.user_id, profile, self.auth.user_id, document_id),
                    )
            job = {
                "id": str(uuid4()),
                "document_id": document_id,
                "profile": profile,
                "state": "pending",
            }
            connection.execute(
                "INSERT INTO knowledge_index_jobs(id,user_id,document_id,profile,state,updated_at) "
                "VALUES (?,?,?,?,'pending',?)",
                (job["id"], self.auth.user_id, document_id, profile, now),
            )
            return job
