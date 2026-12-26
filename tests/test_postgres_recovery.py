import asyncio
import json
import os
import unittest
import uuid
from unittest.mock import AsyncMock

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from pr_review_agent.app_context import AppContext
from pr_review_agent.config import Settings
from pr_review_agent.diff import build_manifest
from pr_review_agent.findings import PostgresFindingStore
from pr_review_agent.jobs import AcceptedEvent, PostgresJobStore, RunResult
from pr_review_agent.models import ChangedFile, GitHubChangedFile, PullRequestContext, Scope, Snapshot
from pr_review_agent.publication import PostgresPublicationStore, PostgresTaskResultStore


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        github_app_id="1",
        github_private_key="key",
        github_webhook_secret="secret",
        groq_api_key="gsk-pg-sentinel",
        llm_provider="groq",
        review_engine="pydantic_ai",
        publication_mode="approval",
        enable_incremental_reviews=False,
    )


class PostgresTwoWorkerRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dsn = os.environ.get("TEST_DATABASE_URL")
        if not self.dsn:
            if os.environ.get("REQUIRE_TEST_DATABASE") == "1":
                self.fail("TEST_DATABASE_URL is required in the database CI job")
            self.skipTest("TEST_DATABASE_URL not set; skipping live PostgreSQL recovery tests")
        if self.dsn == os.environ.get("DATABASE_URL"):
            self.fail("TEST_DATABASE_URL must be isolated from DATABASE_URL")
        self.setup_store = PostgresJobStore(self.dsn, max_attempts=3)
        await self.setup_store.apply_migrations()
        self.tag = uuid.uuid4().hex[:10]
        self.inst_id = 888000000 + int(self.tag[:5], 16) % 900000
        self.run_id = None

    async def asyncTearDown(self):
        if hasattr(self, "setup_store"):
            if self.run_id:
                async with self.setup_store._pool.connection() as conn:
                    async with conn.transaction():
                        await conn.execute("DELETE FROM finding_events WHERE installation_id = %s", (self.inst_id,))
                        await conn.execute("DELETE FROM findings WHERE installation_id = %s", (self.inst_id,))
                        await conn.execute("DELETE FROM review_publications WHERE installation_id = %s", (self.inst_id,))
                        await conn.execute("DELETE FROM review_task_results WHERE run_id = %s", (self.run_id,))
                        await conn.execute("DELETE FROM deliveries WHERE installation_id = %s", (self.inst_id,))
                        await conn.execute("DELETE FROM review_runs WHERE installation_id = %s", (self.inst_id,))
                        await conn.execute("DELETE FROM checkpoint_writes WHERE thread_id = %s", (self.run_id,))
                        await conn.execute("DELETE FROM checkpoint_blobs WHERE thread_id = %s", (self.run_id,))
                        await conn.execute("DELETE FROM checkpoints WHERE thread_id = %s", (self.run_id,))
            await self.setup_store.aclose()

    async def _build_worker_context(self, model, token_sentinel: str, source_sentinel: str):
        settings = _settings()
        job_store = PostgresJobStore(self.dsn, max_attempts=3)
        await job_store.open()
        pool = job_store._pool
        checkpoint_pool = AsyncConnectionPool(
            self.dsn,
            open=False,
            min_size=1,
            max_size=3,
            kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        )
        await checkpoint_pool.open()
        checkpointer = AsyncPostgresSaver(checkpoint_pool)
        await checkpointer.setup()
        ctx = AppContext(
            settings,
            job_store=job_store,
            publication_store=PostgresPublicationStore(pool),
            task_store=PostgresTaskResultStore(pool),
            finding_store=PostgresFindingStore(pool),
            checkpointer=checkpointer,
            pydantic_ai_model=model,
        )
        snap = Snapshot(
            scope=Scope(installation_id=self.inst_id, repository_id="owner/repo", pr_number=7),
            base_sha="base-pg",
            merge_base_sha="base-pg",
            head_sha="head-pg",
        )
        change = GitHubChangedFile(
            filename="a.py",
            status="modified",
            additions=1,
            deletions=1,
            changes=2,
            patch="@@ -1 +1 @@\n-x = 1\n+x = 1 / 0\n",
        )
        gh = ctx.github_client
        gh.get_installation_token = AsyncMock(return_value=token_sentinel)
        gh.get_pull_request = AsyncMock(
            return_value=PullRequestContext(
                number=7,
                title="PG recovery PR",
                html_url="https://x",
                base_sha="base-pg",
                merge_base_sha="base-pg",
                head_sha="head-pg",
                head_ref="feat",
                state="open",
            )
        )
        gh.get_repo_config_text = AsyncMock(return_value=None)
        gh.list_reviews = AsyncMock(return_value=[])
        gh.post_review = AsyncMock(return_value=505)
        gh.get_review_manifest = AsyncMock(
            return_value=(
                build_manifest(snap, [change], settings),
                [
                    ChangedFile(
                        path="a.py",
                        status="modified",
                        additions=1,
                        deletions=1,
                        patch=change.patch,
                        content=f"x = 1 / 0  # {source_sentinel}\n",
                        base_content="x = 1\n",
                    )
                ],
            )
        )
        return ctx, checkpoint_pool

    async def test_two_worker_postgres_resume_skips_completed_specialists_and_keeps_checkpoints_clean(self):
        token_sentinel = f"GH_TOKEN_SENTINEL_{self.tag}"
        source_sentinel = f"SOURCE_SENTINEL_{self.tag}"
        payload = {
            "action": "opened",
            "pull_request": {
                "number": 7,
                "title": "PG recovery PR",
                "body": "",
                "html_url": "https://x",
                "head": {"sha": "head-pg", "ref": "feat"},
                "base": {"sha": "base-pg", "ref": "main"},
            },
            "repository": {"name": "repo", "owner": {"login": "owner"}},
            "installation": {"id": self.inst_id},
        }
        receipt = await self.setup_store.accept(
            AcceptedEvent(
                installation_id=self.inst_id,
                delivery_id=f"pg-rec-{self.tag}",
                event_type="pull_request",
                action="opened",
                repository_id="owner/repo",
                pr_number=7,
                trigger_type="review",
                base_sha="base-pg",
                head_sha="head-pg",
                payload_ref={"pr_payload": payload},
            )
        )
        self.run_id = receipt.run_id

        specialist_calls = 0
        verifier_entered = asyncio.Event()
        block_verifier = True

        def make_model():
            def fn(messages, info):
                nonlocal specialist_calls
                prompt = str(messages)
                tool_name = info.output_tools[0].name if getattr(info, "output_tools", None) else "final_result"
                if "Claim:" in prompt and "Evidence:" in prompt:
                    verifier_entered.set()
                    if block_verifier:
                        raise TimeoutError("simulated crash during verification")
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                tool_name=tool_name,
                                args={
                                    "status": "confirmed",
                                    "reason": "Verified division by zero.",
                                    "evidence_refs": [
                                        {
                                            "repository_id": "owner/repo",
                                            "commit_sha": "head-pg",
                                            "path": "a.py",
                                            "start_line": 1,
                                            "end_line": 1,
                                            "quote": "x = 1 / 0",
                                        }
                                    ],
                                },
                            )
                        ]
                    )
                specialist_calls += 1
                is_testing = "test gap" in prompt.lower()
                cands = []
                if not is_testing:
                    cands.append(
                        {
                            "category": "bug",
                            "severity": "high",
                            "affected_symbol": "x",
                            "primary_location": "a.py:1",
                            "attribution": "introduced",
                            "trigger": "import",
                            "expected": "safe",
                            "actual": "div by zero",
                            "impact": "crash",
                            "suggested_fix": "use 2",
                            "regression_test": "test import",
                            "evidence_refs": [
                                {
                                    "repository_id": "owner/repo",
                                    "commit_sha": "head-pg",
                                    "path": "a.py",
                                    "start_line": 1,
                                    "end_line": 1,
                                    "quote": "x = 1 / 0",
                                }
                            ],
                        }
                    )
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=tool_name,
                            args={"summary": "Checked.", "candidates": cands, "limitations": [], "refused": False},
                        )
                    ]
                )

            return FunctionModel(fn)

        # Worker A: specialists complete and persist; pre-write list_reviews fails so lease stays incomplete.
        ctx_a, cp_a = await self._build_worker_context(make_model(), token_sentinel, source_sentinel)
        try:
            lease_a = await ctx_a.job_store.claim(f"pg-wA-{self.tag}", lease_seconds=60)
            self.assertIsNotNone(lease_a)
            ctx_a.github_client.list_reviews.side_effect = TimeoutError("lost network before publish")
            with self.assertRaises(TimeoutError):
                await ctx_a.execute_review_lease(lease_a)
            self.assertTrue(verifier_entered.is_set())
            saved = await ctx_a.task_store.get_all(self.run_id)
            self.assertEqual(len({k for k in saved if k.startswith(("functional:", "testing:"))}), 2)
            spec_after_a = specialist_calls
        finally:
            await ctx_a.close()
            await cp_a.close()

        # Expire Worker A's lease directly in Postgres.
        async with self.setup_store._pool.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE review_runs SET lease_until = NOW() - INTERVAL '5 seconds' WHERE run_id = %s",
                    (self.run_id,),
                )

        # Worker B: fresh pools & runtime reclaim same run_id; specialists must NOT re-run.
        block_verifier = False
        ctx_b, cp_b = await self._build_worker_context(make_model(), token_sentinel, source_sentinel)
        try:
            lease_b = await ctx_b.job_store.claim(f"pg-wB-{self.tag}", lease_seconds=60)
            self.assertIsNotNone(lease_b)
            self.assertGreater(lease_b.lease_version, lease_a.lease_version)
            res_b = await ctx_b.execute_review_lease(lease_b)
            self.assertEqual(res_b.status, "succeeded")
            self.assertEqual(specialist_calls, spec_after_a)
            ctx_b.github_client.post_review.assert_awaited_once()
            posted = ctx_b.github_client.post_review.await_args.args[3]
            self.assertEqual((posted.event, posted.recommendation), ("REQUEST_CHANGES", "blocked"))
            self.assertFalse(await ctx_b.job_store.finish(lease_a, RunResult(status="failed")))
            self.assertTrue(await ctx_b.job_store.finish(lease_b, res_b))
            findings = await ctx_b.finding_store.list_findings(
                Scope(installation_id=self.inst_id, repository_id="owner/repo", pr_number=7)
            )
            self.assertEqual(len(findings), 1)
            self.assertTrue(findings[0].verified)
        finally:
            await ctx_b.close()
            await cp_b.close()

        # Confirm zero secret/source sentinels persisted in checkpoint tables.
        async with self.setup_store._pool.connection() as conn:
            for tbl, col in (("checkpoints", "checkpoint::text"), ("checkpoint_blobs", "blob"), ("checkpoint_writes", "blob")):
                cur = await conn.execute(f"SELECT {col} FROM {tbl} WHERE thread_id = %s", (self.run_id,))
                for row in await cur.fetchall():
                    raw = row[0]
                    if isinstance(raw, (bytes, bytearray, memoryview)):
                        blob_txt = bytes(raw).decode("utf-8", errors="ignore")
                    else:
                        blob_txt = str(raw or "")
                    self.assertNotIn(token_sentinel, blob_txt)
                    self.assertNotIn(source_sentinel, blob_txt)
                    self.assertNotIn("gsk-pg-sentinel", blob_txt)


if __name__ == "__main__":
    unittest.main()
