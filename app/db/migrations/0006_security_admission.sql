CREATE TABLE admission_limits (
    key TEXT PRIMARY KEY,
    hits INTEGER NOT NULL CHECK(hits>0),
    expires_at REAL NOT NULL
);
CREATE INDEX idx_admission_expiry ON admission_limits(expires_at);
CREATE INDEX idx_runs_admission ON runs(status, deadline);
