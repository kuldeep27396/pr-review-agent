import asyncio
import hashlib
import hmac
import json
import os
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from starlette.requests import Request

from pr_review_agent.app_context import AppContext
from pr_review_agent.config import Settings
from pr_review_agent.jobs import (
    AcceptedEvent,
    InMemoryJobStore,
    PostgresJobStore,
    RunResult,
)
from pr_review_agent.webhook_handler import WebhookHandler
from pr_review_agent.worker import ReviewWorker


def _settings(**overrides) -> Settings:
    defaults = dict(
        _env_file=None,
        github_app_id="1",
        github_private_key="key",
        github_webhook_secret="secret",
        groq_api_key="gsk-test",
        llm_provider="groq",
        publication_mode="shadow",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _event(
    *,
    installation_id: int = 1,
    delivery_id: str = "del-1",
    repository_id: str = "o/r",
    pr_number: int = 7,
    head_sha: str = "sha1",
    trigger_type: str = "review",
    request_id: str | None = None,
) -> AcceptedEvent:
    return AcceptedEvent(
        installation_id=installation_id,
        delivery_id=delivery_id,
        event_type="pull_request" if trigger_type == "review" else "issue_comment",
        action="opened" if trigger_type == "review" else "created",
        repository_id=repository_id,
        pr_number=pr_number,
        trigger_type=trigger_type,
        head_sha=head_sha,
        request_id=request_id,
        payload_ref={"pr_payload": {"dummy": True}},
    )


def _webhook_request(payload: dict, delivery: str | None = "del-1") -> Request:
    body = json.dumps(payload).encode("utf-8")
    sig = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
    headers = [
        (b"content-type", b"application/json"),
        (b"x-github-event", b"pull_request"),
        (b"x-hub-signature-256", sig.encode("utf-8")),
    ]
    if delivery is not None:
        headers.append((b"x-github-delivery", delivery.encode("utf-8")))

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({"type": "http", "method": "POST", "path": "/webhook", "headers": headers}, receive)


class DurableJobsContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_delivery_returns_one_receipt_and_one_job(self):
        store = InMemoryJobStore()
        r1 = await store.accept(_event(delivery_id="dup-1"))
        r2 = await store.accept(_event(delivery_id="dup-1"))
        self.assertEqual(r1.status, "accepted")
        self.assertEqual(r2.status, "duplicate")
        self.assertEqual(r1.run_id, r2.run_id)
        metrics = await store.queue_metrics()
        self.assertEqual(metrics["counts"].get("queued"), 1)

    async def test_explicit_rerun_creates_distinct_run(self):
        store = InMemoryJobStore()
        auto = await store.accept(_event(delivery_id="d1", head_sha="h1", trigger_type="review"))
        rerun = await store.accept(_event(delivery_id="d2", head_sha="h1", trigger_type="rerun", request_id="cmd-99"))
        self.assertNotEqual(auto.run_id, rerun.run_id)
        self.assertGreater(rerun.generation, auto.generation)

    async def test_two_simultaneous_claimers_claim_once(self):
        store = InMemoryJobStore()
        await store.accept(_event(delivery_id="d1"))
        l1, l2 = await asyncio.gather(store.claim("w1"), store.claim("w2"))
        claimed = [x for x in (l1, l2) if x is not None]
        self.assertEqual(len(claimed), 1)

    async def test_expired_lease_fences_stale_worker_completion(self):
        store = InMemoryJobStore()
        receipt = await store.accept(_event(delivery_id="d1"))
        lease_a = await store.claim("worker-A", lease_seconds=60)
        self.assertIsNotNone(lease_a)
        await store.expire_lease_for_test(receipt.run_id)
        lease_b = await store.claim("worker-B", lease_seconds=60)
        self.assertIsNotNone(lease_b)
        self.assertGreater(lease_b.lease_version, lease_a.lease_version)
        self.assertFalse(await store.finish(lease_a, RunResult(status="succeeded")))
        self.assertTrue(await store.finish(lease_b, RunResult(status="succeeded")))
        rec = await store.get_run(receipt.run_id)
        self.assertEqual(rec.state, "succeeded")

    async def test_exhausted_retries_mark_failed_and_support_replay(self):
        store = InMemoryJobStore(max_attempts=2)
        receipt = await store.accept(_event(delivery_id="d1"))
        for _ in range(2):
            lease = await store.claim("w1")
            self.assertIsNotNone(lease)
            await store.finish(lease, RunResult(status="retry", error_code="timeout", retry_after_seconds=0.001))
            await asyncio.sleep(0.01)
        rec = await store.get_run(receipt.run_id)
        self.assertEqual(rec.state, "failed")
        self.assertEqual(rec.last_error_code, "timeout")
        self.assertTrue(await store.replay_run(receipt.run_id))
        rec2 = await store.get_run(receipt.run_id)
        self.assertEqual(rec2.state, "queued")
        self.assertEqual(rec2.attempts, 0)

    async def test_fair_scheduling_and_per_installation_concurrency_limit(self):
        store = InMemoryJobStore()
        await store.accept(_event(installation_id=1, delivery_id="i1-a", pr_number=1))
        await store.accept(_event(installation_id=1, delivery_id="i1-b", pr_number=2))
        await store.accept(_event(installation_id=1, delivery_id="i1-c", pr_number=3))
        await store.accept(_event(installation_id=2, delivery_id="i2-a", pr_number=1))

        first = await store.claim("w1", max_per_installation=1)
        second = await store.claim("w2", max_per_installation=1)
        third = await store.claim("w3", max_per_installation=1)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual({first.installation_id, second.installation_id}, {1, 2})
        self.assertIsNone(third)

    async def test_webhook_returns_202_independent_of_model_and_503_on_rollback(self):
        store = InMemoryJobStore()
        ctx = AppContext(_settings(), job_store=store)
        try:
            ctx.pr_review_graph = AsyncMock()
            handler = WebhookHandler(ctx)
            payload = {
                "action": "opened",
                "pull_request": {"number": 7, "head": {"sha": "abc", "ref": "feat"}},
                "repository": {"name": "r", "owner": {"login": "o"}},
                "installation": {"id": 1},
            }
            resp = await handler.handle_webhook(_webhook_request(payload, delivery="d-fast"))
            self.assertEqual(resp.status_code, 202)
            ctx.pr_review_graph.ainvoke.assert_not_awaited()

            # Missing delivery ID rejected with 400 (never shared "unknown").
            from fastapi import HTTPException

            with self.assertRaises(HTTPException) as exc_ctx:
                await handler.handle_webhook(_webhook_request(payload, delivery=None))
            self.assertEqual(exc_ctx.exception.status_code, 400)

            # Durability outage returns 503.
            store.fail_next_accept = RuntimeError("rollback")
            err_resp = await handler.handle_webhook(_webhook_request(payload, delivery="d-fail"))
            self.assertEqual(err_resp.status_code, 503)
        finally:
            await ctx.close()

    async def test_worker_runs_and_completes_queued_job(self):
        store = InMemoryJobStore()
        receipt = await store.accept(_event(delivery_id="w-job"))
        ctx = AppContext(_settings(), job_store=store)
        try:
            async def executor(lease):
                return RunResult(status="succeeded")

            worker = ReviewWorker(ctx, worker_id="w-test", heartbeat_seconds=0.5, executor=executor)
            did_work = await worker.run_once()
            self.assertTrue(did_work)
            rec = await store.get_run(receipt.run_id)
            self.assertEqual(rec.state, "succeeded")
        finally:
            await ctx.close()

    def test_migration_sql_contains_required_tables_and_indexes(self):
        sql = (Path(__file__).resolve().parent.parent / "migrations" / "001_review_jobs.sql").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS deliveries", sql)
        self.assertIn("PRIMARY KEY (installation_id, delivery_id)", sql)
        self.assertIn("CREATE TABLE IF NOT EXISTS review_runs", sql)
        self.assertIn("idx_review_runs_request_key", sql)
        self.assertIn("pg_constraint", sql)
        self.assertIn("fk_deliveries_run_id", sql)


class PostgresJobStoreIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dsn = os.environ.get("TEST_DATABASE_URL")
        if not self.dsn:
            if os.environ.get("REQUIRE_TEST_DATABASE") == "1":
                self.fail("TEST_DATABASE_URL is required in the database CI job")
            self.skipTest("TEST_DATABASE_URL not set; skipping live PostgreSQL integration tests")
        # Never fall back to DATABASE_URL.
        if self.dsn == os.environ.get("DATABASE_URL"):
            self.fail("TEST_DATABASE_URL must be isolated from DATABASE_URL")
        self.store = PostgresJobStore(self.dsn, max_attempts=2)
        await self.store.apply_migrations()

    async def asyncTearDown(self):
        if hasattr(self, "store"):
            await self.store.aclose()

    async def test_postgres_duplicate_and_lease_fencing(self):
        import uuid

        did = f"pg-{uuid.uuid4().hex}"
        r1 = await self.store.accept(_event(delivery_id=did, head_sha=did))
        r2 = await self.store.accept(_event(delivery_id=did, head_sha=did))
        self.assertEqual(r1.run_id, r2.run_id)
        lease = await self.store.claim("pg-w1", lease_seconds=60)
        self.assertIsNotNone(lease)
        self.assertTrue(await self.store.finish(lease, RunResult(status="succeeded")))
        self.assertFalse(await self.store.finish(lease, RunResult(status="failed")))

    async def test_reapply_migrations_preserves_jobs(self):
        import uuid

        key = f"reapply-{uuid.uuid4().hex}"
        receipt = await self.store.accept(_event(delivery_id=key, head_sha=key))
        try:
            await self.store.apply_migrations()
            duplicate = await self.store.accept(_event(delivery_id=key, head_sha=key))
            self.assertEqual(duplicate.run_id, receipt.run_id)
            self.assertEqual(duplicate.status, "duplicate")
            async with self.store._pool.connection() as conn:
                cur = await conn.execute(
                    """
                    SELECT COUNT(*) FROM pg_constraint
                    WHERE conrelid = 'deliveries'::regclass
                      AND conname = 'fk_deliveries_run_id'
                      AND condeferrable AND condeferred AND convalidated
                    """
                )
                self.assertEqual((await cur.fetchone())[0], 1)
            # Invalid foreign key must fail at outer COMMIT (deferred constraint), not savepoint release.
            async with self.store._pool.connection() as bad_conn:
                with self.assertRaises(Exception):
                    async with bad_conn.transaction():
                        await bad_conn.execute(
                            """
                            INSERT INTO deliveries (installation_id, delivery_id, event_type, action, run_id)
                            VALUES (999999, %s, 'pull_request', 'opened', %s)
                            """,
                            (f"bad-{key}", f"missing-run-{key}"),
                        )
        finally:
            async with self.store._pool.connection() as conn:
                async with conn.transaction():
                    await conn.execute("DELETE FROM deliveries WHERE run_id = %s", (receipt.run_id,))
                    await conn.execute("DELETE FROM review_runs WHERE run_id = %s", (receipt.run_id,))


if __name__ == "__main__":
    unittest.main()
