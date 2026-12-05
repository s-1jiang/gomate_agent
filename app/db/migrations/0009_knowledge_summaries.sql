ALTER TABLE knowledge_documents ADD COLUMN summary TEXT NOT NULL DEFAULT '';
ALTER TABLE knowledge_documents ADD COLUMN summary_version INTEGER NOT NULL DEFAULT 0;
CREATE INDEX idx_knowledge_summary_pending ON knowledge_documents(summary_version, created_at, id)
    WHERE deleted_at IS NULL;
