ALTER TABLE runs ADD COLUMN context_hash TEXT;
ALTER TABLE runs ADD COLUMN engine_version TEXT;
ALTER TABLE runs ADD COLUMN recovery_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE runs ADD COLUMN trace_id TEXT;

CREATE TABLE workflow_steps (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    node_key TEXT NOT NULL,
    agent TEXT NOT NULL,
    stage TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('model','tool')),
    state TEXT NOT NULL CHECK(state IN ('prepared','sent','succeeded','failed','unknown')),
    owner_fence INTEGER NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1,
    input_hash TEXT NOT NULL,
    output_json TEXT,
    error_code TEXT,
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    duration_ms REAL,
    reuse_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE(run_id,node_key)
);
CREATE INDEX idx_workflow_steps_run ON workflow_steps(run_id,started_at);

-- Separate accounting retention: deleting a conversation must not refund its consumed budget.
CREATE TABLE model_calls (
    id TEXT PRIMARY KEY,
    run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
    user_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    model TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('reserved','sent','settled','unknown','released')),
    error_code TEXT,
    reserved_tokens INTEGER NOT NULL,
    reserved_cost INTEGER,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_hit_tokens INTEGER,
    cache_miss_tokens INTEGER,
    reasoning_tokens INTEGER,
    actual_cost INTEGER,
    pricing_json TEXT NOT NULL,
    day_start INTEGER NOT NULL,
    minute_start INTEGER NOT NULL,
    lease_until REAL NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX idx_model_calls_active ON model_calls(state,lease_until);
CREATE INDEX idx_model_calls_run ON model_calls(run_id,created_at);
CREATE TABLE model_accounts (
    account_key TEXT NOT NULL,
    window_start INTEGER NOT NULL,
    tokens INTEGER NOT NULL DEFAULT 0,
    cost INTEGER NOT NULL DEFAULT 0,
    requests INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(account_key,window_start)
);

CREATE TABLE model_reconciliations (
    call_id TEXT PRIMARY KEY REFERENCES model_calls(id),
    evidence_sha256 TEXT NOT NULL,
    recorded_by TEXT NOT NULL,
    usage_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE provider_circuits (
    key TEXT PRIMARY KEY,
    failures INTEGER NOT NULL,
    open_until REAL NOT NULL,
    updated_at REAL NOT NULL
);
