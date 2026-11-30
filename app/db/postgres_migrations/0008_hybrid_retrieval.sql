CREATE UNIQUE INDEX idx_chunks_owner_id ON knowledge_chunks(user_id,id);

CREATE TABLE knowledge_lexical_index (
    chunk_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    tokenizer_version TEXT NOT NULL,
    token_count INTEGER NOT NULL,
    FOREIGN KEY(user_id,chunk_id) REFERENCES knowledge_chunks(user_id,id) ON DELETE CASCADE
);
CREATE TABLE knowledge_terms (
    chunk_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    term TEXT NOT NULL,
    frequency INTEGER NOT NULL CHECK(frequency>0),
    PRIMARY KEY(chunk_id,term),
    FOREIGN KEY(user_id,chunk_id) REFERENCES knowledge_chunks(user_id,id) ON DELETE CASCADE
);
CREATE INDEX idx_knowledge_terms_lookup ON knowledge_terms(user_id,term,chunk_id);

CREATE TABLE knowledge_embeddings (
    chunk_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    dimensions INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    embedding_json TEXT NOT NULL,
    PRIMARY KEY(chunk_id,profile),
    FOREIGN KEY(user_id,chunk_id) REFERENCES knowledge_chunks(user_id,id) ON DELETE CASCADE
);
CREATE INDEX idx_embeddings_owner_profile ON knowledge_embeddings(user_id,profile);

CREATE TABLE knowledge_index_jobs (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','running','ready','failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    fencing_token INTEGER NOT NULL DEFAULT 0,
    lease_until DOUBLE PRECISION NOT NULL DEFAULT 0,
    next_attempt_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    error_code TEXT,
    updated_at DOUBLE PRECISION NOT NULL,
    UNIQUE(document_id,profile),
    FOREIGN KEY(user_id,document_id) REFERENCES knowledge_documents(user_id,id) ON DELETE CASCADE
);
CREATE INDEX idx_index_jobs_pending ON knowledge_index_jobs(state,next_attempt_at,lease_until);

-- Content-free supplier accounting. Unknown calls retain their conservative allocation.
CREATE TABLE retrieval_provider_calls (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
    job_id TEXT REFERENCES knowledge_index_jobs(id) ON DELETE SET NULL,
    operation TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('reserved','sent','succeeded','unknown','released')),
    input_units BIGINT NOT NULL,
    actual_tokens BIGINT,
    lease_until DOUBLE PRECISION NOT NULL,
    day_start BIGINT NOT NULL,
    minute_start BIGINT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    error_code TEXT
);
CREATE INDEX idx_retrieval_calls_capacity ON retrieval_provider_calls(state,lease_until);
CREATE INDEX idx_retrieval_calls_daily ON retrieval_provider_calls(day_start,user_id);

ALTER TABLE runs ADD COLUMN retrieval_diagnostics_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE runs ADD COLUMN retrieval_context_hash TEXT;
