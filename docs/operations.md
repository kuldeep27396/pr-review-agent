# Operations & Recovery Runbook

## Processes and Health Checks

- **Web process:** `uvicorn pr_review_agent.main:app --host 0.0.0.0 --port ${PORT:-3000}`
  - `GET /health`: process liveness (`200` when configured, `503` degraded).
  - `GET /ready`: durable readiness check including PostgreSQL connectivity (`200` ready, `503` not ready).
- **Worker process:** `python -m pr_review_agent.worker`
  - Required whenever `DATABASE_URL` is configured. A web process alone cannot consume queued jobs.
  - Default new worker deployments to `PUBLICATION_MODE=shadow`.

## Migrations

Apply additive SQL files under `migrations/` in sorted order (`001` through `004`) before starting new workers. Defer destructive schema cleanup until old workers are drained and backups are verified.

## Queue Inspection & Safe Replay

```sql
SELECT state, COUNT(*) FROM review_runs GROUP BY state;
SELECT run_id, installation_id, repository_id, pr_number, attempts, last_error_code, updated_at
FROM review_runs WHERE state = 'failed' ORDER BY updated_at DESC LIMIT 20;
```

To replay a failed run safely, reset via `JobStore.replay_run(run_id)` after reconciling any pending `review_publications` row.

## Unknown-Write Reconciliation

Query `review_publications` where `state = 'ambiguous'`. Search GitHub PR reviews for `<!-- pr-review-agent:op=<operation_id> -->` authored by the GitHub App bot on `intended_commit_sha`:

- Exact match found: record `state = 'published'` and `remote_id`.
- Confirmed absent: safe to mark `pending` and replay.
- Multiple matches or commit mismatch: keep held for manual maintainer review.

## Emergency Pause & Rollback

1. Set `PUBLICATION_MODE=off` immediately to halt all remote writes without dropping durable receipts.
2. Revert the web/worker image to the previous release while keeping the advisory guard intact.
3. Reconcile any `publishing`/`ambiguous` intents before re-enabling `shadow` or `advisory`.

## Data Restoration & Incident Ownership

- Restore PostgreSQL from point-in-time backup into an isolated database before cutover.
- Re-check `deliveries` and `review_publications` to avoid replaying already-published operations.
- Every incident that produces a false approval, duplicate write, or tenant mix-up must be added to `evals/cases/` before promoting again.
