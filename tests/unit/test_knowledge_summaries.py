from app.core.identity import AuthContext
from app.db.database import Database
from app.db.repositories import AuthRepository, ConversationRepository
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.summaries import (
    CATALOG_CHARS,
    SUMMARY_CHARS,
    backfill_summary,
    routing_catalog,
    summarize,
)
from app.schemas.knowledge import DocumentCreate


def test_summary_covers_separated_sections_and_is_bounded():
    text = (
        "# 交通\n乘地铁到校。\n"
        + "这是一段较长的背景介绍。" * 1000
        + "\n# 预约\n周六活动须提前预约。"
    )
    result = summarize(text)
    assert "交通" in result and "预约" in result
    assert len(result) <= SUMMARY_CHARS and result == summarize(text)


def test_visible_catalog_requires_an_explicit_model_retrieval_decision():
    import pytest
    from pydantic import ValidationError

    from app.schemas.maps import KnowledgeRoutingDecision

    with pytest.raises(ValidationError):
        KnowledgeRoutingDecision(kind="answer", answer="没有明确判断")
    assert not KnowledgeRoutingDecision(
        kind="answer", answer="你好", knowledge_needed=False
    ).knowledge_needed


def test_catalog_bounds_prompt_size_but_keeps_every_visible_document():
    documents = [
        {"title": f"资料{i}" + "长标题" * 50, "summary": "摘要内容" * 100, "summary_version": 1}
        for i in range(100)
    ]
    result = routing_catalog(documents)
    assert len(result["documents"]) == 100
    assert (
        sum(len(row["title"]) + len(row["summary"]) for row in result["documents"]) <= CATALOG_CHARS
    )
    assert all(row["summary_truncated"] for row in result["documents"])


def test_old_documents_backfill_without_provider_and_deleted_documents_stay_deleted(tmp_path):
    database = Database(tmp_path / "legacy.db")
    database.migrate()
    user = AuthRepository(database).register("owner", "test-hash")
    auth = AuthContext(user["id"], "owner")
    sid = ConversationRepository(database, auth).create("summary")["id"]
    knowledge = KnowledgeRepository(database, auth)
    doc = knowledge.create(
        DocumentCreate(title="资料", content="周六开放，提前预约。", session_id=sid)
    )
    with database.connect(write=True) as connection:
        connection.execute(
            "UPDATE knowledge_documents SET summary='',summary_version=0 WHERE id=?", (doc["id"],)
        )
    assert backfill_summary(database)
    assert not backfill_summary(database)
    restored = knowledge.list_documents(sid)[0]
    assert restored["summary"] and restored["summary_version"] == 1
    knowledge.delete(doc["id"])
    assert not backfill_summary(database)
    assert knowledge.catalog(sid) == []
