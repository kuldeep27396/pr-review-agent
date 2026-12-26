-- PR 07: Scoped PR findings memory and append-only lifecycle events.
-- Additive migration; safe alongside 001 and 002.

CREATE TABLE IF NOT EXISTS findings (
    finding_id TEXT PRIMARY KEY,
    installation_id BIGINT NOT NULL,
    repository_id TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    category TEXT NOT NULL,
    severity TEXT NOT NULL,
    canonical_symbol TEXT NOT NULL DEFAULT '',
    root_cause TEXT NOT NULL,
    primary_path TEXT NOT NULL,
    display_line INTEGER NOT NULL DEFAULT 1,
    evidence_anchors JSONB NOT NULL DEFAULT '[]'::jsonb,
    status TEXT NOT NULL CHECK (status IN ('open', 'still_present', 'needs_verification', 'resolved', 'dismissed')),
    verified BOOLEAN NOT NULL DEFAULT FALSE,
    first_seen_sha TEXT NOT NULL DEFAULT '',
    last_seen_sha TEXT NOT NULL DEFAULT '',
    resolved_sha TEXT,
    resolution_evidence TEXT NOT NULL DEFAULT '',
    dismissed_by TEXT,
    dismissal_reason TEXT NOT NULL DEFAULT '',
    thread_root_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_findings_scope_fingerprint
    ON findings (installation_id, repository_id, pr_number, fingerprint);

CREATE INDEX IF NOT EXISTS idx_findings_scope_status
    ON findings (installation_id, repository_id, pr_number, status);

CREATE TABLE IF NOT EXISTS finding_events (
    event_id TEXT PRIMARY KEY,
    finding_id TEXT NOT NULL REFERENCES findings(finding_id),
    installation_id BIGINT NOT NULL,
    repository_id TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'system',
    reason TEXT NOT NULL DEFAULT '',
    commit_sha TEXT NOT NULL DEFAULT '',
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_finding_events_finding
    ON finding_events (finding_id, created_at ASC);
