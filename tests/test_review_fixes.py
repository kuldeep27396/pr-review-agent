import hashlib
import hmac
import json
import logging
import unittest
from unittest.mock import AsyncMock

from pydantic_ai.models.test import TestModel
from starlette.requests import Request

from pr_review_agent.app_context import AppContext
from pr_review_agent.config import Settings
from pr_review_agent.diff import build_manifest
from pr_review_agent.findings import (
    FindingCandidate,
    InMemoryFindingStore,
    TaskOutcome,
    reconcile,
)
from pr_review_agent.jobs import AcceptedEvent, InMemoryJobStore
from pr_review_agent.models import (
    ChangedFile,
    GitHubAccount,
    GitHubChangedFile,
    GitHubReviewComment,
    PullRequestContext,
    ReviewOutput,
    Scope,
    Snapshot,
)
from pr_review_agent.policy import Decision
from pr_review_agent.pr_review_graph import build_pr_review_graph, initial_state_from_payload
from pr_review_agent.publication import (
    InMemoryPublicationStore,
    InMemoryTaskResultStore,
    Publisher,
    StoredTaskResult,
    make_operation_id,
    operation_marker,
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
        publication_mode="advisory",
        enable_incremental_reviews=False,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _req(event: str, payload: dict, delivery: str) -> Request:
    body = json.dumps(payload).encode("utf-8")
    sig = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/webhook",
            "headers": [
                (b"content-type", b"application/json"),
                (b"x-github-event", event.encode("utf-8")),
                (b"x-github-delivery", delivery.encode("utf-8")),
                (b"x-hub-signature-256", sig.encode("utf-8")),
            ],
        },
        receive,
    )


def _pr_payload(head_sha: str = "head-1") -> dict:
    return {
        "action": "opened",
        "pull_request": {
            "number": 7,
            "title": "PR",
            "body": "",
            "html_url": "https://x",
            "head": {"sha": head_sha, "ref": "feat"},
            "base": {"sha": "base-1", "ref": "main"},
        },
        "repository": {"name": "repo", "owner": {"login": "owner"}},
        "installation": {"id": 1},
    }


def _configure_fake_gh(gh: AsyncMock, settings: Settings, head_sha: str = "head-1", repo_config: str | None = None) -> None:
    pr = PullRequestContext(
        number=7,
        title="PR",
        body="",
        html_url="https://x",
        base_sha="base-1",
        merge_base_sha="base-1",
        head_sha=head_sha,
        head_ref="feat",
        state="open",
    )
    gh.get_installation_token = AsyncMock(return_value="tok-sentinel")
    gh.get_pull_request = AsyncMock(return_value=pr)
    gh.get_repo_config_text = AsyncMock(return_value=repo_config)
    gh.get_optional_file_content = AsyncMock(return_value="def f():\n    return 1\n")
    gh.list_reviews = AsyncMock(return_value=[])
    gh.list_review_comments = AsyncMock(return_value=[])
    gh.post_review = AsyncMock(return_value=101)
    gh.post_issue_comment = AsyncMock()
    gh.reply_to_review_comment = AsyncMock(return_value=202)
    snap = Snapshot(scope=Scope(installation_id=1, repository_id="owner/repo", pr_number=7), base_sha="base-1", merge_base_sha="base-1", head_sha=head_sha)
    change = GitHubChangedFile(filename="a.py", status="modified", additions=1, deletions=1, changes=2, patch="@@ -1 +1 @@\n-x = 1\n+x = 2\n")
    gh.get_review_manifest = AsyncMock(
        return_value=(
            build_manifest(snap, [change], settings),
            [ChangedFile(path="a.py", status="modified", additions=1, deletions=1, patch=change.patch, content="x = 2\n", base_content="x = 1\n")],
        )
    )


class PR32ReviewRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_01_failed_inline_review_can_be_retried_and_succeeds_once(self):
        ctx = AppContext(_settings())
        try:
            _configure_fake_gh(ctx.github_client, ctx.settings)
            ctx.pr_review_graph = AsyncMock()
            ctx.pr_review_graph.ainvoke.side_effect = [RuntimeError("boom"), {}]
            handler = WebhookHandler(ctx)

            r1 = await handler.handle_webhook(_req("pull_request", _pr_payload(), "d-1"))
            self.assertEqual(r1.status_code, 500)
            # Same delivery retry succeeds.
            r2 = await handler.handle_webhook(_req("pull_request", _pr_payload(), "d-1"))
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(json.loads(r2.body)["status"], "processed")
            # Subsequent duplicate after success is suppressed.
            r3 = await handler.handle_webhook(_req("pull_request", _pr_payload(), "d-2"))
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(json.loads(r3.body)["status"], "duplicate")
            self.assertEqual(ctx.pr_review_graph.ainvoke.await_count, 2)
        finally:
            await ctx.close()

    async def test_02_queued_staff_review_command_runs_review_and_reply(self):
        store = InMemoryJobStore()
        ctx = AppContext(_settings(), job_store=store)
        try:
            _configure_fake_gh(ctx.github_client, ctx.settings)
            ctx.llm_client.chat = AsyncMock(
                side_effect=[
                    json.dumps({"assessment": "APPROVE", "summary": "Checked.", "issues": []}),
                    "- clean summary",
                    "Here is the answer to your /staff-review prompt.",
                ]
            )
            handler = WebhookHandler(ctx)
            cmd_payload = {
                "action": "created",
                "comment": {
                    "id": 55,
                    "body": "/staff-review check auth",
                    "author_association": "OWNER",
                    "updated_at": "2026-12-26T12:00:00Z",
                    "user": {"login": "owner", "type": "User"},
                },
                "issue": {"number": 7, "pull_request": {"url": "https://x", "merged_at": None}},
                "repository": {"name": "repo", "owner": {"login": "owner"}},
                "installation": {"id": 1},
            }
            resp = await handler.handle_webhook(_req("issue_comment", cmd_payload, "d-cmd"))
            self.assertEqual(resp.status_code, 202)
            run_id = json.loads(resp.body)["run_id"]

            worker = ReviewWorker(ctx, worker_id="w1")
            self.assertTrue(await worker.run_once())
            rec = await store.get_run(run_id)
            self.assertEqual(rec.state, "succeeded")
            ctx.github_client.post_review.assert_awaited_once()
            ctx.github_client.post_issue_comment.assert_awaited_once()
        finally:
            await ctx.close()

    async def test_03_questions_never_supersede_review_or_each_other(self):
        store = InMemoryJobStore()
        r_rev = await store.accept(
            AcceptedEvent(installation_id=1, delivery_id="d1", event_type="pull_request", action="opened", repository_id="owner/repo", pr_number=7, trigger_type="review", head_sha="h1")
        )
        r_q1 = await store.accept(
            AcceptedEvent(installation_id=1, delivery_id="d2", event_type="pull_request_review_comment", action="created", repository_id="owner/repo", pr_number=7, trigger_type="answer", head_sha="h1", request_id="c1:v1")
        )
        r_q2 = await store.accept(
            AcceptedEvent(installation_id=1, delivery_id="d3", event_type="pull_request_review_comment", action="created", repository_id="owner/repo", pr_number=7, trigger_type="answer", head_sha="h1", request_id="c2:v1")
        )
        self.assertTrue(await store.is_latest_generation(r_rev.run_id))
        self.assertTrue(await store.is_latest_generation(r_q1.run_id))
        self.assertTrue(await store.is_latest_generation(r_q2.run_id))

        # Newer automatic review DOES supersede earlier automatic review.
        r_rev2 = await store.accept(
            AcceptedEvent(installation_id=1, delivery_id="d4", event_type="pull_request", action="synchronize", repository_id="owner/repo", pr_number=7, trigger_type="review", head_sha="h2")
        )
        self.assertFalse(await store.is_latest_generation(r_rev.run_id))
        self.assertTrue(await store.is_latest_generation(r_rev2.run_id))
        self.assertTrue(await store.is_latest_generation(r_q1.run_id))

    async def test_04_editing_question_or_command_creates_new_job_same_edit_dedupes(self):
        store = InMemoryJobStore()
        ctx = AppContext(_settings(), job_store=store)
        try:
            handler = WebhookHandler(ctx)
            q_base = {
                "action": "created",
                "comment": {"id": 9, "body": "@agent q1", "updated_at": "t1", "user": {"login": "u", "type": "User"}},
                "pull_request": {"number": 7, "head": {"sha": "h1", "ref": "f"}, "base": {"sha": "b1", "ref": "main"}},
                "repository": {"name": "repo", "owner": {"login": "owner"}},
                "installation": {"id": 1},
            }
            r1 = await handler.handle_webhook(_req("pull_request_review_comment", q_base, "del-q1"))
            q_edit1 = json.loads(json.dumps(q_base))
            q_edit1["action"] = "edited"
            q_edit1["comment"]["body"] = "@agent q1 revised"
            q_edit1["comment"]["updated_at"] = "t2"
            r2 = await handler.handle_webhook(_req("pull_request_review_comment", q_edit1, "del-q2"))
            r2_dup = await handler.handle_webhook(_req("pull_request_review_comment", q_edit1, "del-q2-retry"))
            q_edit2 = json.loads(json.dumps(q_edit1))
            q_edit2["comment"]["body"] = "@agent q1 revised again"
            q_edit2["comment"]["updated_at"] = "t3"
            r3 = await handler.handle_webhook(_req("pull_request_review_comment", q_edit2, "del-q3"))

            id1 = json.loads(r1.body)["run_id"]
            id2 = json.loads(r2.body)["run_id"]
            id2_dup = json.loads(r2_dup.body)["run_id"]
            id3 = json.loads(r3.body)["run_id"]
            self.assertEqual(len({id1, id2, id3}), 3)
            self.assertEqual(id2, id2_dup)
        finally:
            await ctx.close()

    async def test_05_custom_repo_bot_alias_works_inline_and_queued(self):
        custom_toml = '[review]\nbot_aliases = ["@custom-reviewer"]\n'
        payload = {
            "action": "created",
            "comment": {"id": 12, "body": "@custom-reviewer explain", "updated_at": "t1", "path": "a.py", "user": {"login": "u", "type": "User"}},
            "pull_request": {"number": 7, "head": {"sha": "head-1", "ref": "f"}, "base": {"sha": "base-1", "ref": "main"}},
            "repository": {"name": "repo", "owner": {"login": "owner"}},
            "installation": {"id": 1},
        }
        # Inline
        ctx_inline = AppContext(_settings())
        try:
            _configure_fake_gh(ctx_inline.github_client, ctx_inline.settings, repo_config=custom_toml)
            ctx_inline.llm_client.chat = AsyncMock(return_value="Custom alias reply.")
            resp = await WebhookHandler(ctx_inline).handle_webhook(_req("pull_request_review_comment", payload, "d-alias-1"))
            self.assertEqual(resp.status_code, 200)
            ctx_inline.github_client.reply_to_review_comment.assert_awaited_once()
        finally:
            await ctx_inline.close()

        # Queued
        store = InMemoryJobStore()
        ctx_q = AppContext(_settings(), job_store=store)
        try:
            _configure_fake_gh(ctx_q.github_client, ctx_q.settings, repo_config=custom_toml)
            ctx_q.llm_client.chat = AsyncMock(return_value="Queued custom alias reply.")
            resp = await WebhookHandler(ctx_q).handle_webhook(_req("pull_request_review_comment", payload, "d-alias-2"))
            self.assertEqual(resp.status_code, 202)
            await ReviewWorker(ctx_q, worker_id="w1").run_once()
            ctx_q.github_client.reply_to_review_comment.assert_awaited_once()
        finally:
            await ctx_q.close()

    async def test_08_and_09_resume_restores_completed_analysis_and_fresh_worker_keeps_findings(self):
        settings = _settings()
        task_store = InMemoryTaskResultStore()
        finding_store = InMemoryFindingStore()
        await task_store.put(
            StoredTaskResult(
                run_id="run-r",
                task_id="file:a.py",
                status="completed",
                result_summary={
                    "assessment": "COMMENT",
                    "summary": "Found issue earlier.",
                    "issues": [{"line": 1, "type": "bug", "severity": "high", "message": "Real bug", "suggestion": "Fix"}],
                    "patch": "@@ -1 +1 @@\n-x = 1\n+x = 2\n",
                },
            )
        )
        gh = AsyncMock()
        _configure_fake_gh(gh, settings)
        llm = AsyncMock()
        g = build_pr_review_graph(settings, gh, llm, logging.getLogger("r"), task_store=task_store, finding_store=finding_store)
        from pr_review_agent.models import PullRequestWebhookPayload

        await g.ainvoke(initial_state_from_payload(PullRequestWebhookPayload.model_validate(_pr_payload()), "run-r", run_id="run-r"))
        posted = gh.post_review.await_args.args[3]
        self.assertNotIn("No eligible files were submitted", posted.body)
        self.assertIn("1/1", posted.body)
        self.assertIn("Real bug", posted.body)
        llm.chat.assert_not_awaited()

    async def test_10_omission_on_completed_task_does_not_close_verified_finding(self):
        scope = Scope(installation_id=1, repository_id="owner/repo", pr_number=7)
        snap = Snapshot(scope=scope, base_sha="b", merge_base_sha="b", head_sha="h1")
        cand = FindingCandidate(category="bug", severity="high", canonical_symbol="fn", root_cause="critical flaw", primary_path="a.py", display_line=1, evidence_anchors=["a.py"], verified=True)
        rec1 = reconcile([], [TaskOutcome(task_id="t1", path="a.py", status="completed", candidates=[cand])], snap)
        rec2 = reconcile(rec1.findings, [TaskOutcome(task_id="t2", path="a.py", status="completed", candidates=[])], snap.model_copy(update={"head_sha": "h2"}))
        self.assertEqual(rec2.findings[0].status, "needs_verification")
        self.assertEqual(len(rec2.verification_requests), 1)
        self.assertEqual(rec2.resolved_findings, [])

    async def test_11_lost_response_reconciles_reply_without_duplicate(self):
        pub_store = InMemoryPublicationStore()
        op_id = make_operation_id("run-reply", "reply", "comment:42")
        gh = AsyncMock()
        gh.get_pull_request.return_value = PullRequestContext(
            number=7, title="PR", html_url="https://x", base_sha="base-1", head_sha="head-1", head_ref="f", state="open"
        )
        gh.list_review_comments.side_effect = [
            [],
            [
                GitHubReviewComment(
                    id=7001,
                    body=f"{operation_marker(op_id)}\nanswer",
                    in_reply_to_id=42,
                    user=GitHubAccount(login="pr-agent[bot]", type="Bot"),
                )
            ],
        ]
        gh.reply_to_review_comment.side_effect = TimeoutError("lost reply ack")
        publisher = Publisher(gh, pub_store, logging.getLogger("pub"))
        snap = Snapshot(scope=Scope(installation_id=1, repository_id="owner/repo", pr_number=7), base_sha="base-1", merge_base_sha="base-1", head_sha="head-1")
        rcpt = await publisher.publish(
            "run-reply",
            Decision(coverage="complete", recommendation="no_findings", github_event="COMMENT"),
            review=ReviewOutput(event="COMMENT", body="", comments=[], analyses=[]),
            owner="owner",
            repo="repo",
            snapshot=snap,
            installation_token="tok",
            publication_mode="advisory",
            kind="reply",
            target_key="comment:42",
            reply_body="answer",
            in_reply_to=42,
        )
        self.assertEqual(rcpt.state, "published")
        self.assertEqual(rcpt.remote_id, "7001")
        self.assertTrue(rcpt.reconciled)

    async def test_12_inline_run_clears_runtime_maps_after_returning(self):
        ctx = AppContext(_settings())
        try:
            _configure_fake_gh(ctx.github_client, ctx.settings)
            ctx.llm_client.chat = AsyncMock(
                side_effect=[
                    json.dumps({"assessment": "APPROVE", "summary": "Safe.", "issues": []}),
                    "- clean",
                ]
            )
            resp = await WebhookHandler(ctx).handle_webhook(_req("pull_request", _pr_payload(), "d-clean"))
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(ctx.graph_runtime.tokens, {})
            self.assertEqual(ctx.graph_runtime.files, {})
            self.assertEqual(ctx.graph_runtime.reviews, {})
            self.assertEqual(ctx.graph_runtime.pr_contexts, {})
            self.assertEqual(ctx.graph_runtime.effective_settings, {})
            self.assertEqual(ctx.graph_runtime.manifests, {})
        finally:
            await ctx.close()

    async def test_13_review_engine_pydantic_ai_dispatches_without_legacy_llm_chat(self):
        fake_model = TestModel(custom_output_args={"summary": "Safe.", "candidates": [], "limitations": [], "refused": False})
        ctx = AppContext(_settings(review_engine="pydantic_ai"), pydantic_ai_model=fake_model)
        try:
            _configure_fake_gh(ctx.github_client, ctx.settings)
            ctx.llm_client.chat = AsyncMock(side_effect=AssertionError("legacy LLMClient.chat must not be called"))
            resp = await WebhookHandler(ctx).handle_webhook(_req("pull_request", _pr_payload(), "d-pai"))
            self.assertEqual(resp.status_code, 200)
            ctx.llm_client.chat.assert_not_awaited()
            ctx.github_client.post_review.assert_awaited_once()
        finally:
            await ctx.close()


if __name__ == "__main__":
    unittest.main()
