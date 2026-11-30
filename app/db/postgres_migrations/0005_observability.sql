ALTER TABLE runs ADD COLUMN started_at TEXT;
ALTER TABLE runs ADD COLUMN business_outcome TEXT;
CREATE INDEX idx_runs_observability ON runs(created_at, user_id, status);

CREATE TABLE provider_observations (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK(provider IN ('deepseek', 'amap', 'tavily')),
    operation TEXT NOT NULL CHECK(operation IN ('completion', 'places', 'route', 'research')),
    status TEXT NOT NULL CHECK(status IN ('succeeded', 'failed', 'cancelled')),
    error_code TEXT,
    duration_ms DOUBLE PRECISION NOT NULL CHECK(duration_ms >= 0),
    input_tokens INTEGER CHECK(input_tokens >= 0),
    output_tokens INTEGER CHECK(output_tokens >= 0),
    created_at TEXT NOT NULL
);
CREATE INDEX idx_provider_observations_run ON provider_observations(run_id, created_at);
CREATE INDEX idx_provider_observations_created ON provider_observations(created_at);
