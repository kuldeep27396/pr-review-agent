-- PR 06: Per-task durable results and reconciled GitHub publication intents.
-- Additive migration; safe to apply alongside 001_review_jobs.sql.

CREATE TABLE IF NOT EXISTS review_task_results (
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('completed', 'failed', 'skipped')),
    result_summary JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (run_id, task_id)
);

CREATE TABLE IF NOT EXISTS review_publications (
    operation_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('review', 'reply')),
    target_key TEXT NOT NULL,
    installation_id BIGINT NOT NULL,
    repository_id TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    intended_base_sha TEXT NOT NULL DEFAULT '',
    intended_commit_sha TEXT NOT NULL,
    event TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending', 'publishing', 'published', 'superseded', 'ambiguous', 'failed', 'skipped')),
    remote_id TEXT,
    post_write_head_drift BOOLEAN NOT NULL DEFAULT FALSE,
    error_code TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_review_publications_unique_target
    ON review_publications (run_id, kind, target_key);

CREATE INDEX IF NOT EXISTS idx_review_publications_scope_state
    ON review_publications (installation_id, repository_id, pr_number, state);
