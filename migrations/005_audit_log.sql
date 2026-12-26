-- PR 15: Enterprise audit history and tenant deletion tracking.
-- Additive migration; safe alongside 001-004.

CREATE TABLE IF NOT EXISTS audit_events (
    audit_id TEXT PRIMARY KEY,
    installation_id BIGINT NOT NULL,
    repository_id TEXT NOT NULL,
    pr_number INTEGER NOT NULL DEFAULT 0,
    actor_login TEXT NOT NULL,
    action TEXT NOT NULL,
    policy_version TEXT NOT NULL DEFAULT '',
    engine_version TEXT NOT NULL DEFAULT '',
    run_id TEXT,
    remote_review_id TEXT,
    allowed BOOLEAN NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_audit_events_scope
    ON audit_events (installation_id, repository_id, created_at DESC);
