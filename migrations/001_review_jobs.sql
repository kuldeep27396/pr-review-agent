-- PR 05: Durable webhook deliveries and review job queue.
-- Additive migration; safe to apply before draining previous workers.

CREATE TABLE IF NOT EXISTS deliveries (
    installation_id BIGINT NOT NULL,
    delivery_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT '',
    run_id TEXT,
    receipt_status TEXT NOT NULL DEFAULT 'accepted',
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (installation_id, delivery_id)
);

CREATE TABLE IF NOT EXISTS review_runs (
    run_id TEXT PRIMARY KEY,
    installation_id BIGINT NOT NULL,
    repository_id TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    action TEXT NOT NULL,
    trigger_type TEXT NOT NULL,
    base_sha TEXT NOT NULL DEFAULT '',
    merge_base_sha TEXT NOT NULL DEFAULT '',
    head_sha TEXT NOT NULL DEFAULT '',
    request_key TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'succeeded', 'failed', 'superseded', 'cancelled')),
    payload_ref JSONB NOT NULL DEFAULT '{}'::jsonb,
    available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    lease_owner TEXT,
    lease_until TIMESTAMPTZ,
    lease_version BIGINT NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    last_error_code TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Automatic runs deduplicate per scoped snapshot; explicit reruns include a distinct request_id in request_key.
CREATE UNIQUE INDEX IF NOT EXISTS idx_review_runs_request_key
    ON review_runs (installation_id, repository_id, pr_number, request_key);

CREATE INDEX IF NOT EXISTS idx_review_runs_runnable
    ON review_runs (state, available_at, installation_id, created_at)
    WHERE state IN ('queued', 'running');

CREATE INDEX IF NOT EXISTS idx_review_runs_scope_generation
    ON review_runs (installation_id, repository_id, pr_number, generation DESC);

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'deliveries'::regclass
      AND conname = 'fk_deliveries_run_id'
      AND contype = 'f' AND confrelid = 'review_runs'::regclass
      AND conkey = ARRAY[(SELECT attnum FROM pg_attribute
                          WHERE attrelid = 'deliveries'::regclass AND attname = 'run_id')]
      AND confkey = ARRAY[(SELECT attnum FROM pg_attribute
                           WHERE attrelid = 'review_runs'::regclass AND attname = 'run_id')]
      AND condeferrable AND condeferred AND convalidated
  ) THEN
    ALTER TABLE deliveries
      ADD CONSTRAINT fk_deliveries_run_id
      FOREIGN KEY (run_id) REFERENCES review_runs(run_id)
      DEFERRABLE INITIALLY DEFERRED;
  END IF;
END $$;
