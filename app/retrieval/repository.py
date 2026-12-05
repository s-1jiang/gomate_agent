"""Private documents, source authorization and synchronous BM25 compatibility API."""

import hashlib
import json
import time
from uuid import uuid4

from app.core.errors import AppError, not_found
from app.core.identity import AuthContext
from app.db.database import Database
from app.db.postgres import lock_resource
from app.db.repositories import now_iso, require_conversation
from app.retrieval.provider import configured, profile
from app.retrieval.ranking import terms as terms
from app.retrieval.service import sources_for
from app.retrieval.store import RetrievalStore, index_chunk
from app.retrieval.summaries import SUMMARY_VERSION, summarize
from app.schemas.knowledge import DocumentCreate


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def chunks(content: str):
    """Retain exact normalized source text and 1-based line positions."""
    pieces, size, start, previous_line = [], 0, 1, 1
    for line_number, line in enumerate(content.splitlines(keepends=True), 1):
        for offset in range(0, len(line), 1000):
            part = line[offset : offset + 1000]
            if pieces and size + len(part) > 1000:
                yield "".join(pieces), start, previous_line
                pieces, size = [], 0
            if not pieces:
                start = line_number
            pieces.append(part)
            size += len(part)
            previous_line = line_number
    if pieces:
        yield "".join(pieces), start, previous_line


def visible_sources(connection, auth: AuthContext, session_id: str, sources: list) -> list:
    """Reauthorize each source on history reads; deleted evidence is not exposed."""
    result = []
    for source in sources:
        if not source.get("available", True):
            result.append(source)
            continue
        row = connection.execute(
            "SELECT 1 FROM knowledge_documents d JOIN knowledge_chunks c "
            "ON c.document_id = d.id AND c.user_id = d.user_id "
            "WHERE d.user_id = ? AND d.id = ? AND c.id = ? AND d.deleted_at IS NULL "
            "AND (d.session_id IS NULL OR d.session_id = ?) "
            "AND d.content_hash = ? AND c.content_hash = ?",
            (
                auth.user_id,
                source["document_id"],
                source["chunk_id"],
                session_id,
                source["document_hash"],
                source["content_hash"],
            ),
        ).fetchone()
        result.append(
            source
            if row
            else {
                "label": source["label"],
                "cited": source["cited"],
                "available": False,
            }
        )
    return result


def verify_catalog_snapshot(connection, auth, session_id, snapshot):
    if not snapshot:
        return
    marks = ",".join("?" for _ in snapshot)
    current = {
        row["id"]: row
        for row in connection.execute(
            "SELECT id,content_hash,document_version FROM knowledge_documents "
            "WHERE user_id=? AND deleted_at IS NULL AND (session_id IS NULL OR session_id=?) "
            "AND id IN (" + marks + ")",
            (auth.user_id, session_id, *(row["id"] for row in snapshot)),
        ).fetchall()
    }
    for row in snapshot:
        live = current.get(row["id"])
        if live is None or any(
            live[key] != row[key] for key in ("content_hash", "document_version")
        ):
            raise AppError("KNOWLEDGE_CHANGED", "资料已删除或更新，请重新发送问题", 409)


class KnowledgeRepository:
    def __init__(self, database: Database, auth: AuthContext):
        self.database, self.auth = database, auth

    def create(self, body: DocumentCreate, *, settings=None) -> dict:
        content = body.content.replace("\r\n", "\n").replace("\r", "\n")
        item = {
            "id": str(uuid4()),
            "title": body.title,
            "source_ref": body.source_ref or body.title,
            "scope": body.scope,
            "session_id": body.session_id,
            "document_version": 1,
            "content_hash": digest(content),
            "created_at": now_iso(),
            "summary": summarize(content),
            "summary_version": SUMMARY_VERSION,
        }
        slices = list(chunks(content))
        with self.database.connect(write=True) as connection:
            lock_resource(connection, "knowledge:" + self.auth.user_id)
            if body.session_id:
                require_conversation(connection, self.auth, body.session_id)
            count = connection.execute(
                "SELECT COUNT(*) FROM knowledge_documents WHERE user_id = ? AND deleted_at IS NULL",
                (self.auth.user_id,),
            ).fetchone()[0]
            if count >= 100:
                raise AppError("KNOWLEDGE_LIMIT", "最多保存 100 份资料，请先删除不需要的资料", 409)
            connection.execute(
                "INSERT INTO knowledge_documents(id, user_id, session_id, title, source_ref, "
                "content_hash, created_at, summary, summary_version) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    item["id"],
                    self.auth.user_id,
                    body.session_id,
                    item["title"],
                    item["source_ref"],
                    item["content_hash"],
                    item["created_at"],
                    item["summary"],
                    item["summary_version"],
                ),
            )
            connection.executemany(
                "INSERT INTO knowledge_chunks(id, user_id, document_id, text, start_line, "
                "end_line, content_hash) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (str(uuid4()), self.auth.user_id, item["id"], text, start, end, digest(text))
                    for text, start, end in slices
                ],
            )
            for row in connection.execute(
                "SELECT c.*,d.title FROM knowledge_chunks c JOIN knowledge_documents d "
                "ON c.document_id=d.id AND c.user_id=d.user_id WHERE d.user_id=? AND d.id=?",
                (self.auth.user_id, item["id"]),
            ).fetchall():
                index_chunk(connection, dict(row))
            enabled = settings is not None and configured(settings)
            if enabled:
                connection.execute(
                    "INSERT INTO knowledge_index_jobs(id,user_id,document_id,profile,"
                    "state,updated_at) "
                    "VALUES (?,?,?,?,'pending',?)",
                    (str(uuid4()), self.auth.user_id, item["id"], profile(settings), time.time()),
                )
        return {
            **item,
            "chunk_count": len(slices),
            "index_status": "pending" if enabled else "disabled",
        }

    def list_documents(self, session_id: str | None) -> list[dict]:
        with self.database.connect() as connection:
            if session_id:
                require_conversation(connection, self.auth, session_id)
            rows = connection.execute(
                "SELECT d.*, COUNT(c.id) AS chunk_count FROM knowledge_documents d "
                "JOIN knowledge_chunks c ON c.user_id = d.user_id AND c.document_id = d.id "
                "WHERE d.user_id = ? AND d.deleted_at IS NULL "
                "AND (d.session_id IS NULL OR d.session_id = ?) GROUP BY d.id "
                "ORDER BY d.created_at DESC, d.id DESC",
                (self.auth.user_id, session_id),
            ).fetchall()
        return [{**dict(row), "scope": "session" if row["session_id"] else "user"} for row in rows]

    def catalog(self, session_id):
        with self.database.connect() as connection:
            require_conversation(connection, self.auth, session_id)
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT id,title,summary,summary_version,document_version,content_hash "
                    "FROM knowledge_documents WHERE user_id=? AND deleted_at IS NULL "
                    "AND (session_id IS NULL OR session_id=?) ORDER BY created_at,id",
                    (self.auth.user_id, session_id),
                ).fetchall()
            ]

    def delete(self, document_id: str) -> None:
        with self.database.connect(write=True) as connection:
            lock_resource(connection, "knowledge:" + self.auth.user_id)
            row = connection.execute(
                "SELECT id FROM knowledge_documents WHERE user_id = ? AND id = ? "
                "AND deleted_at IS NULL",
                (self.auth.user_id, document_id),
            ).fetchone()
            if row is None:
                raise not_found()
            connection.execute(
                "UPDATE knowledge_documents SET deleted_at = ?,summary='',summary_version=0 "
                "WHERE user_id = ? AND id = ?",
                (now_iso(), self.auth.user_id, document_id),
            )
            connection.execute(
                "DELETE FROM knowledge_chunks WHERE user_id = ? AND document_id = ?",
                (self.auth.user_id, document_id),
            )
            connection.execute(
                "UPDATE knowledge_index_jobs SET state='failed',error_code='RAG_DOCUMENT_DELETED',"
                "lease_until=0 WHERE document_id=? AND user_id=?",
                (document_id, self.auth.user_id),
            )
            snapshots = connection.execute(
                "SELECT id, sources_json FROM messages WHERE user_id = ? AND sources_json != '[]'",
                (self.auth.user_id,),
            ).fetchall()
            for snapshot in snapshots:
                sources = json.loads(snapshot["sources_json"])
                if not any(item.get("document_id") == document_id for item in sources):
                    continue
                cleaned = [
                    {"label": item["label"], "cited": item["cited"], "available": False}
                    if item.get("document_id") == document_id
                    else item
                    for item in sources
                ]
                connection.execute(
                    "UPDATE messages SET sources_json = ? WHERE user_id = ? AND id = ?",
                    (json.dumps(cleaned, ensure_ascii=False), self.auth.user_id, snapshot["id"]),
                )

    def search(self, session_id: str, query: str, limit: int = 5) -> list[dict]:
        store = RetrievalStore(self.database, self.auth)
        ranking = store.lexical(session_id, query, limit)
        return sources_for(store.authorize(session_id, [item[0] for item in ranking]))
