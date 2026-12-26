-- PR 12: Governed repository/organization memory and scoped developer feedback.
-- Additive migration; safe alongside 001-003.

CREATE TABLE IF NOT EXISTS memory_entries (
    entry_id TEXT PRIMARY KEY,
    installation_id BIGINT NOT NULL,
    repository_id TEXT,
    tier TEXT NOT NULL CHECK (tier IN ('organization', 'repository')),
    path_glob TEXT NOT NULL DEFAULT '**',
    rule_key TEXT NOT NULL,
    content TEXT NOT NULL,
    provenance TEXT NOT NULL,
    approved_by TEXT,
    evidence_digest TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    last_verified_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_memory_entries_scope
    ON memory_entries (installation_id, repository_id, tier, active);

CREATE TABLE IF NOT EXISTS review_feedback (
    feedback_id TEXT PRIMARY KEY,
    finding_id TEXT NOT NULL,
    installation_id BIGINT NOT NULL,
    repository_id TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    actor_login TEXT NOT NULL,
    actor_authorized BOOLEAN NOT NULL DEFAULT FALSE,
    reason TEXT NOT NULL CHECK (reason IN ('confirmed', 'false_positive', 'intentional', 'duplicate', 'out_of_scope', 'incorrect_fix')),
    note TEXT NOT NULL DEFAULT '',
    weak_signal BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_review_feedback_finding
    ON review_feedback (installation_id, repository_id, finding_id);
