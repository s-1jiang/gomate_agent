CREATE TABLE admission_limits (
    key TEXT PRIMARY KEY,
    hits INTEGER NOT NULL CHECK(hits>0),
    expires_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX idx_admission_expiry ON admission_limits(expires_at);
CREATE INDEX idx_runs_admission ON runs(status, deadline);

CREATE TABLE data_imports (
    source_sha256 TEXT PRIMARY KEY,
    counts_json TEXT NOT NULL,
    imported_at TEXT NOT NULL
);

CREATE INDEX idx_runs_deadline_active ON runs(deadline) WHERE status IN ('queued','running');
CREATE INDEX idx_jobs_unpublished ON run_jobs(created_at) WHERE published_at IS NULL;
