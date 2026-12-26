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
    gh.list_issue_comments = AsyncMock(return_value=[])
    gh.post_review = AsyncMock(return_value=101)
    gh.post_issue_comment = AsyncMock(return_value=303)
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

    async def test_f1_queued_command_retry_supersedes_on_head_or_base_drift_and_resumes_same_snapshot(self):
        from unittest.mock import patch

        def _cmd_payload():
            return {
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

        def _set_pr_snapshot(gh, settings, *, base_sha: str, head_sha: str, line: str):
            pr = PullRequestContext(
                number=7,
                title="PR",
                body="",
                html_url="https://x",
                base_sha=base_sha,
                merge_base_sha=base_sha,
                head_sha=head_sha,
                head_ref="feat",
                state="open",
            )
            gh.get_pull_request = AsyncMock(return_value=pr)
            snap = Snapshot(
                scope=Scope(installation_id=1, repository_id="owner/repo", pr_number=7),
                base_sha=base_sha,
                merge_base_sha=base_sha,
                head_sha=head_sha,
            )
            change = GitHubChangedFile(
                filename="a.py",
                status="modified",
                additions=1,
                deletions=1,
                changes=2,
                patch=f"@@ -1 +1 @@\n-x = 1\n+{line}\n",
            )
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
                            content=f"{line}\n",
                            base_content="x = 1\n",
                        )
                    ],
                )
            )

        with patch("pr_review_agent.jobs.compute_backoff_seconds", return_value=0.0):
            # Case 1: Head drifts A -> B between attempts; retry must supersede without posting.
            store = InMemoryJobStore(max_attempts=3)
            ctx = AppContext(_settings(publication_mode="approval"), job_store=store)
            try:
                _configure_fake_gh(ctx.github_client, ctx.settings, head_sha="A")
                _set_pr_snapshot(ctx.github_client, ctx.settings, base_sha="base-1", head_sha="A", line="x = 2")
                ctx.github_client.list_reviews = AsyncMock(side_effect=[TimeoutError("pre-write timeout"), []])
                ctx.llm_client.chat = AsyncMock(
                    side_effect=[
                        json.dumps({"assessment": "APPROVE", "summary": "A is clean.", "issues": []}),
                        "- clean",
                        "Answer A",
                    ]
                )
                handler = WebhookHandler(ctx)
                resp = await handler.handle_webhook(_req("issue_comment", _cmd_payload(), "d-f1-head"))
                run_id = json.loads(resp.body)["run_id"]
                worker = ReviewWorker(ctx, worker_id="w1")
                self.assertTrue(await worker.run_once())
                self.assertEqual((await store.get_run(run_id)).state, "queued")
                self.assertEqual((await store.get_run(run_id)).head_sha, "A")

                _set_pr_snapshot(ctx.github_client, ctx.settings, base_sha="base-1", head_sha="B", line="x = 1 / 0")
                self.assertTrue(await worker.run_once())
                retried = await store.get_run(run_id)
                self.assertEqual(retried.state, "superseded")
                self.assertEqual(retried.head_sha, "A")
                ctx.github_client.post_review.assert_not_awaited()
                ctx.github_client.post_issue_comment.assert_not_awaited()

                # A separate review event for B must actually see "1 / 0".
                seen_prompts: list[str] = []

                async def capture_chat(messages, **kwargs):
                    seen_prompts.append(str(messages))
                    if len(seen_prompts) == 1:
                        return json.dumps({"assessment": "COMMENT", "summary": "Div by zero.", "issues": []})
                    return "- div by zero"

                ctx.llm_client.chat = AsyncMock(side_effect=capture_chat)
                b_resp = await handler.handle_webhook(_req("pull_request", _pr_payload(head_sha="B"), "d-f1-b"))
                self.assertEqual(b_resp.status_code, 202)
                self.assertTrue(await worker.run_once())
                self.assertTrue(any("1 / 0" in p for p in seen_prompts))
            finally:
                await ctx.close()

            # Case 2: Base-only drift base-1 -> base-2 must supersede retry too.
            store_base = InMemoryJobStore(max_attempts=3)
            ctx_base = AppContext(_settings(), job_store=store_base)
            try:
                _configure_fake_gh(ctx_base.github_client, ctx_base.settings, head_sha="A")
                _set_pr_snapshot(ctx_base.github_client, ctx_base.settings, base_sha="base-1", head_sha="A", line="x = 2")
                ctx_base.github_client.list_reviews = AsyncMock(side_effect=[TimeoutError("pre-write timeout"), []])
                ctx_base.llm_client.chat = AsyncMock(
                    side_effect=[
                        json.dumps({"assessment": "APPROVE", "summary": "A is clean.", "issues": []}),
                        "- clean",
                    ]
                )
                resp = await WebhookHandler(ctx_base).handle_webhook(_req("issue_comment", _cmd_payload(), "d-f1-base"))
                run_id = json.loads(resp.body)["run_id"]
                worker = ReviewWorker(ctx_base, worker_id="w1")
                self.assertTrue(await worker.run_once())
                _set_pr_snapshot(ctx_base.github_client, ctx_base.settings, base_sha="base-2", head_sha="A", line="x = 2")
                self.assertTrue(await worker.run_once())
                self.assertEqual((await store_base.get_run(run_id)).state, "superseded")
                ctx_base.github_client.post_review.assert_not_awaited()
                ctx_base.github_client.post_issue_comment.assert_not_awaited()
            finally:
                await ctx_base.close()

            # Case 3: Unchanged snapshot resumes with zero extra file-analysis LLM calls.
            store_same = InMemoryJobStore(max_attempts=3)
            ctx_same = AppContext(_settings(), job_store=store_same)
            try:
                _configure_fake_gh(ctx_same.github_client, ctx_same.settings, head_sha="A")
                _set_pr_snapshot(ctx_same.github_client, ctx_same.settings, base_sha="base-1", head_sha="A", line="x = 2")
                ctx_same.github_client.list_reviews = AsyncMock(side_effect=[TimeoutError("pre-write timeout"), []])
                ctx_same.llm_client.chat = AsyncMock(
                    side_effect=[
                        json.dumps({"assessment": "COMMENT", "summary": "Issue on A.", "issues": [{"line": 1, "type": "bug", "severity": "medium", "message": "Check x", "suggestion": "fix"}]}),
                        "- summary",
                        "- summary 2",
                        "Answer A",
                    ]
                )
                resp = await WebhookHandler(ctx_same).handle_webhook(_req("issue_comment", _cmd_payload(), "d-f1-same"))
                run_id = json.loads(resp.body)["run_id"]
                worker = ReviewWorker(ctx_same, worker_id="w1")
                self.assertTrue(await worker.run_once())
                first_calls = ctx_same.llm_client.chat.await_count
                self.assertTrue(await worker.run_once())
                self.assertEqual((await store_same.get_run(run_id)).state, "succeeded")
                # Only summary + answer on retry; file analysis was restored, not re-run.
                ctx_same.github_client.post_review.assert_awaited_once()
                posted = ctx_same.github_client.post_review.await_args.args[3]
                self.assertIn("Check x", posted.body)
                self.assertLessEqual(ctx_same.llm_client.chat.await_count - first_calls, 2)
            finally:
                await ctx_same.close()

    async def test_f1_automatic_request_key_includes_base_sha(self):
        store = InMemoryJobStore()
        r1 = await store.accept(
            AcceptedEvent(installation_id=1, delivery_id="d1", event_type="pull_request", action="synchronize", repository_id="owner/repo", pr_number=7, trigger_type="review", base_sha="base-1", head_sha="head-1")
        )
        r2 = await store.accept(
            AcceptedEvent(installation_id=1, delivery_id="d2", event_type="pull_request", action="synchronize", repository_id="owner/repo", pr_number=7, trigger_type="review", base_sha="base-2", head_sha="head-1")
        )
        self.assertNotEqual(r1.run_id, r2.run_id)
        self.assertFalse(await store.is_latest_generation(r1.run_id))

    async def test_f1_publisher_never_retargets_published_intent_to_new_snapshot(self):
        pub_store = InMemoryPublicationStore()
        gh = AsyncMock()
        gh.get_pull_request.return_value = PullRequestContext(
            number=7, title="PR", html_url="https://x", base_sha="base-1", head_sha="head-B", head_ref="feat", state="open"
        )
        gh.list_reviews.return_value = []
        gh.post_review.return_value = 99
        publisher = Publisher(gh, pub_store, logging.getLogger("pub"))
        snap_a = Snapshot(scope=Scope(installation_id=1, repository_id="owner/repo", pr_number=7), base_sha="base-1", merge_base_sha="base-1", head_sha="head-A")
        snap_b = snap_a.model_copy(update={"head_sha": "head-B"})
        gh.get_pull_request.return_value = PullRequestContext(
            number=7, title="PR", html_url="https://x", base_sha="base-1", head_sha="head-A", head_ref="feat", state="open"
        )
        r_a = await publisher.publish("run-pin", Decision(coverage="complete", recommendation="no_findings", github_event="COMMENT"), review=ReviewOutput(event="COMMENT", body="a", comments=[], analyses=[]), owner="owner", repo="repo", snapshot=snap_a, installation_token="tok", publication_mode="advisory")
        self.assertEqual(r_a.state, "published")
        gh.get_pull_request.return_value = PullRequestContext(
            number=7, title="PR", html_url="https://x", base_sha="base-1", head_sha="head-B", head_ref="feat", state="open"
        )
        r_b = await publisher.publish("run-pin", Decision(coverage="complete", recommendation="no_findings", github_event="COMMENT"), review=ReviewOutput(event="COMMENT", body="b", comments=[], analyses=[]), owner="owner", repo="repo", snapshot=snap_b, installation_token="tok", publication_mode="advisory")
        self.assertEqual(r_b.state, "superseded")
        intent = await pub_store.get_by_target("run-pin", "review", "summary")
        self.assertEqual(intent.state, "published")
        self.assertEqual(intent.intended_commit_sha, "head-A")

    async def test_f1_unversioned_task_row_is_cache_miss(self):
        settings = _settings()
        task_store = InMemoryTaskResultStore()
        await task_store.put(
            StoredTaskResult(
                run_id="run-uv",
                task_id="file:a.py",
                status="completed",
                result_summary={"assessment": "APPROVE", "summary": "Old unversioned.", "issues": []},
            )
        )
        gh = AsyncMock()
        _configure_fake_gh(gh, settings)
        llm = AsyncMock()
        llm.chat.side_effect = [
            json.dumps({"assessment": "APPROVE", "summary": "Freshly reviewed.", "issues": []}),
            "- fresh",
        ]
        g = build_pr_review_graph(settings, gh, llm, logging.getLogger("uv"), task_store=task_store)
        from pr_review_agent.models import PullRequestWebhookPayload

        await g.ainvoke(initial_state_from_payload(PullRequestWebhookPayload.model_validate(_pr_payload()), "run-uv", run_id="run-uv"))
        self.assertEqual(llm.chat.await_count, 2)

    async def test_f2_inline_question_redelivery_uses_one_marker_and_edit_gets_new_marker(self):
        ctx = AppContext(_settings())
        try:
            _configure_fake_gh(ctx.github_client, ctx.settings)
            remote_replies: list[GitHubReviewComment] = []
            lookup_calls = 0

            async def fake_list_comments(owner, repo, pr_number, token):
                nonlocal lookup_calls
                lookup_calls += 1
                if lookup_calls == 1:
                    return []
                if lookup_calls == 2:
                    raise TimeoutError("lookup timed out right after lost POST ack")
                return list(remote_replies)

            async def fake_reply(owner, repo, pr_number, in_reply_to, body, token):
                remote_replies.append(
                    GitHubReviewComment(
                        id=8000 + len(remote_replies),
                        body=body,
                        in_reply_to_id=in_reply_to,
                        user=GitHubAccount(login="pr-agent[bot]", type="Bot"),
                    )
                )
                if len(remote_replies) == 1:
                    raise TimeoutError("lost ack after GitHub saved reply")
                return remote_replies[-1].id

            ctx.github_client.list_review_comments = AsyncMock(side_effect=fake_list_comments)
            ctx.github_client.reply_to_review_comment = AsyncMock(side_effect=fake_reply)
            ctx.llm_client.chat = AsyncMock(return_value="One answer")

            q_payload = {
                "action": "created",
                "comment": {
                    "id": 42,
                    "body": "@agent why?",
                    "updated_at": "2026-12-26T12:00:00Z",
                    "path": "a.py",
                    "user": {"login": "u", "type": "User"},
                },
                "pull_request": {"number": 7, "head": {"sha": "head-1", "ref": "f"}, "base": {"sha": "base-1", "ref": "main"}},
                "repository": {"name": "repo", "owner": {"login": "owner"}},
                "installation": {"id": 1},
            }
            handler = WebhookHandler(ctx)
            responses = [
                await handler.handle_webhook(_req("pull_request_review_comment", q_payload, "d-q-1")),
                await handler.handle_webhook(_req("pull_request_review_comment", q_payload, "d-q-1")),
                await handler.handle_webhook(_req("pull_request_review_comment", q_payload, "d-q-1")),
            ]
            self.assertEqual([r.status_code for r in responses], [500, 200, 200])
            self.assertEqual(json.loads(responses[-1].body)["status"], "duplicate")
            self.assertEqual(len(remote_replies), 1)
            ctx.github_client.reply_to_review_comment.assert_awaited_once()

            # Genuine edit gets a distinct marker and posts a second reply.
            q_edit = json.loads(json.dumps(q_payload))
            q_edit["action"] = "edited"
            q_edit["comment"]["body"] = "@agent why now?"
            q_edit["comment"]["updated_at"] = "2026-12-26T12:01:00Z"
            r_edit = await handler.handle_webhook(_req("pull_request_review_comment", q_edit, "d-q-edit"))
            self.assertEqual(r_edit.status_code, 200)
            self.assertEqual(len(remote_replies), 2)
            self.assertNotEqual(remote_replies[0].body.splitlines()[0], remote_replies[1].body.splitlines()[0])
        finally:
            await ctx.close()

    async def test_f2_ambiguous_intent_with_empty_or_failed_lookup_never_reposts(self):
        pub_store = InMemoryPublicationStore()
        op_id = make_operation_id("run-amb", "reply", "comment:42")
        gh = AsyncMock()
        gh.get_pull_request.return_value = PullRequestContext(
            number=7, title="PR", html_url="https://x", base_sha="base-1", head_sha="head-1", head_ref="f", state="open"
        )
        gh.list_review_comments.side_effect = [
            [],
            TimeoutError("lookup down after write"),
            [],
            TimeoutError("still down"),
        ]
        gh.reply_to_review_comment.side_effect = TimeoutError("lost ack")
        publisher = Publisher(gh, pub_store, logging.getLogger("pub"))
        snap = Snapshot(scope=Scope(installation_id=1, repository_id="owner/repo", pr_number=7), base_sha="base-1", merge_base_sha="base-1", head_sha="head-1")
        kwargs = dict(
            decision=Decision(coverage="complete", recommendation="no_findings", github_event="COMMENT"),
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
        r1 = await publisher.publish("run-amb", **kwargs)
        r2 = await publisher.publish("run-amb", **kwargs)
        r3 = await publisher.publish("run-amb", **kwargs)
        self.assertEqual([r1.state, r2.state, r3.state], ["ambiguous", "ambiguous", "ambiguous"])
        self.assertEqual(gh.reply_to_review_comment.await_count, 1)
        self.assertEqual(r1.operation_id, op_id)

    async def test_f2_comment_revision_run_id_isolated_across_installations(self):
        store = InMemoryJobStore()
        r1 = await store.accept(
            AcceptedEvent(installation_id=1, delivery_id="d1", event_type="pull_request_review_comment", action="created", repository_id="owner/repo", pr_number=7, trigger_type="answer", head_sha="h1", request_id="42:created:t1:abc")
        )
        r2 = await store.accept(
            AcceptedEvent(installation_id=2, delivery_id="d1", event_type="pull_request_review_comment", action="created", repository_id="owner/repo", pr_number=7, trigger_type="answer", head_sha="h1", request_id="42:created:t1:abc")
        )
        r1_new_head = await store.accept(
            AcceptedEvent(installation_id=1, delivery_id="d2", event_type="pull_request_review_comment", action="created", repository_id="owner/repo", pr_number=7, trigger_type="answer", head_sha="h2", request_id="42:created:t1:abc")
        )
        self.assertNotEqual(r1.run_id, r2.run_id)
        self.assertEqual(r1.run_id, r1_new_head.run_id)
        self.assertEqual(r1_new_head.status, "duplicate")

    async def test_f3_staff_review_issue_reply_reconciles_paginated_and_respects_superseded_and_modes(self):
        from unittest.mock import patch

        from pr_review_agent.models import GitHubIssueComment

        def _cmd_payload(comment_id: int = 55):
            return {
                "action": "created",
                "comment": {
                    "id": comment_id,
                    "body": "/staff-review check auth",
                    "author_association": "OWNER",
                    "updated_at": "2026-12-26T12:00:00Z",
                    "user": {"login": "owner", "type": "User"},
                },
                "issue": {"number": 7, "pull_request": {"url": "https://x", "merged_at": None}},
                "repository": {"name": "repo", "owner": {"login": "owner"}},
                "installation": {"id": 1},
            }

        with patch("pr_review_agent.jobs.compute_backoff_seconds", return_value=0.0):
            # Case 1: Lost issue POST ack + failed immediate lookup, bot comment appears on retry;
            # must produce 1 review and 1 issue reply with distinct operation IDs.
            store = InMemoryJobStore(max_attempts=3)
            ctx = AppContext(_settings(), job_store=store)
            try:
                _configure_fake_gh(ctx.github_client, ctx.settings)
                saved_issues: list[GitHubIssueComment] = []
                list_calls = 0

                async def fake_list_issue(owner, repo, issue_number, token):
                    nonlocal list_calls
                    list_calls += 1
                    if list_calls == 1:
                        return []
                    if list_calls == 2:
                        raise TimeoutError("issue lookup down")
                    return list(saved_issues)

                async def fake_post_issue(owner, repo, issue_number, body, token):
                    saved_issues.append(
                        GitHubIssueComment(
                            id=9001,
                            body=body,
                            user=GitHubAccount(login="pr-agent[bot]", type="Bot"),
                        )
                    )
                    raise TimeoutError("lost issue comment ack")

                ctx.github_client.list_issue_comments = AsyncMock(side_effect=fake_list_issue)
                ctx.github_client.post_issue_comment = AsyncMock(side_effect=fake_post_issue)
                ctx.llm_client.chat = AsyncMock(
                    side_effect=[
                        json.dumps({"assessment": "APPROVE", "summary": "Safe.", "issues": []}),
                        "- clean",
                        "Same answer",
                        "Same answer",
                    ]
                )
                handler = WebhookHandler(ctx)
                resp = await handler.handle_webhook(_req("issue_comment", _cmd_payload(), "d-f3-1"))
                run_id = json.loads(resp.body)["run_id"]
                worker = ReviewWorker(ctx, worker_id="w1")
                self.assertTrue(await worker.run_once())
                self.assertEqual((await store.get_run(run_id)).state, "queued")
                self.assertTrue(await worker.run_once())
                self.assertEqual((await store.get_run(run_id)).state, "succeeded")
                ctx.github_client.post_review.assert_awaited_once()
                ctx.github_client.post_issue_comment.assert_awaited_once()
                review_intent = await ctx.publication_store.get_by_target(run_id, "review", "summary")
                reply_intent = await ctx.publication_store.get_by_target(run_id, "reply", "issue-comment:55")
                self.assertIsNotNone(reply_intent)
                self.assertEqual(reply_intent.remote_id, "9001")
                self.assertNotEqual(review_intent.operation_id, reply_intent.operation_id)
                ctx.github_client.list_review_comments.assert_not_awaited()
            finally:
                await ctx.close()

            # Case 2: PR closes right before review publication -> superseded, zero reviews, zero issue replies.
            store_closed = InMemoryJobStore(max_attempts=3)
            ctx_closed = AppContext(_settings(), job_store=store_closed)
            try:
                _configure_fake_gh(ctx_closed.github_client, ctx_closed.settings)
                open_pr = ctx_closed.github_client.get_pull_request.return_value
                closed_pr = open_pr.model_copy(update={"state": "closed"})
                ctx_closed.github_client.get_pull_request = AsyncMock(side_effect=[open_pr, open_pr, closed_pr])
                ctx_closed.github_client.list_issue_comments = AsyncMock(return_value=[])
                ctx_closed.llm_client.chat = AsyncMock(
                    side_effect=[
                        json.dumps({"assessment": "APPROVE", "summary": "Safe.", "issues": []}),
                        "- clean",
                    ]
                )
                resp = await WebhookHandler(ctx_closed).handle_webhook(_req("issue_comment", _cmd_payload(), "d-f3-closed"))
                run_id = json.loads(resp.body)["run_id"]
                await ReviewWorker(ctx_closed, worker_id="w1").run_once()
                self.assertEqual((await store_closed.get_run(run_id)).state, "superseded")
                ctx_closed.github_client.post_review.assert_not_awaited()
                ctx_closed.github_client.post_issue_comment.assert_not_awaited()
            finally:
                await ctx_closed.close()

            # Case 3: off / shadow modes produce zero writes and zero answer LLM calls.
            for mode in ("off", "shadow"):
                store_m = InMemoryJobStore(max_attempts=2)
                ctx_m = AppContext(_settings(publication_mode=mode), job_store=store_m)
                try:
                    _configure_fake_gh(ctx_m.github_client, ctx_m.settings)
                    ctx_m.github_client.list_issue_comments = AsyncMock(return_value=[])
                    ctx_m.llm_client.chat = AsyncMock(
                        side_effect=[
                            json.dumps({"assessment": "APPROVE", "summary": "Safe.", "issues": []}),
                            "- clean",
                        ]
                    )
                    resp = await WebhookHandler(ctx_m).handle_webhook(_req("issue_comment", _cmd_payload(), f"d-f3-{mode}"))
                    run_id = json.loads(resp.body)["run_id"]
                    await ReviewWorker(ctx_m, worker_id="w1").run_once()
                    self.assertEqual((await store_m.get_run(run_id)).state, "succeeded")
                    ctx_m.github_client.post_review.assert_not_awaited()
                    ctx_m.github_client.post_issue_comment.assert_not_awaited()
                finally:
                    await ctx_m.close()

    async def test_f3_list_issue_comments_paginates_and_ignores_spoofed_or_multiple_markers(self):
        from unittest.mock import MagicMock

        from pr_review_agent.github import GitHubClient
        from pr_review_agent.publication import find_matching_remote_issue_comment

        gh = GitHubClient(_settings(), logging.getLogger("gh"))
        try:
            page1 = [
                {"id": i, "body": f"c{i}", "user": {"login": "u", "type": "User"}}
                for i in range(1, 101)
            ]
            page2 = [
                {"id": 9001, "body": f"{operation_marker('op-abc')}\nhi", "user": {"login": "pr-agent[bot]", "type": "Bot"}}
            ]
            gh._installation_request = AsyncMock(side_effect=[MagicMock(json=lambda: page1), MagicMock(json=lambda: page2)])
            comments = await gh.list_issue_comments("owner", "repo", 7, "tok")
            self.assertEqual(len(comments), 101)
            status, rid = find_matching_remote_issue_comment(comments, operation_id="op-abc")
            self.assertEqual((status, rid), ("matched", "9001"))

            # Non-bot user copying marker must be ignored.
            spoofed = comments[:1] + [comments[-1].model_copy(update={"id": 999, "user": GitHubAccount(login="evil", type="User")})]
            self.assertEqual(find_matching_remote_issue_comment(spoofed, operation_id="op-abc"), ("none", None))

            # Multiple bot matches must be ambiguous.
            dup = [comments[-1], comments[-1].model_copy(update={"id": 9002})]
            self.assertEqual(find_matching_remote_issue_comment(dup, operation_id="op-abc"), ("ambiguous", None))
        finally:
            await gh.aclose()

    async def test_f4_reconciliation_preserves_verifier_failure_and_confirmed_blocker_on_pydantic_ai(self):
        from pydantic_ai.models.function import FunctionModel
        from pydantic_ai.messages import ModelResponse, ToolCallPart

        from pr_review_agent.findings import StoredFinding, make_fingerprint
        from pr_review_agent.models import PullRequestWebhookPayload

        def _make_model(verifier_mode: str):
            def fn(messages, info):
                agent_name = getattr(info, "output_tools", None)
                tool_name = agent_name[0].name if agent_name else "final_result"
                prompt_text = str(messages)
                if "adversarial code review verifier" in prompt_text or "Claim:" in prompt_text:
                    if verifier_mode == "timeout":
                        raise TimeoutError("verifier timed out")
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
                                            "commit_sha": "head-1",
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
                if "b.py" in prompt_text and "a.py" not in prompt_text:
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                tool_name=tool_name,
                                args={"summary": "Removed file.", "candidates": [], "limitations": [], "refused": False},
                            )
                        ]
                    )
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=tool_name,
                            args={
                                "summary": "Found div by zero.",
                                "candidates": [
                                    {
                                        "category": "bug",
                                        "severity": "high",
                                        "affected_symbol": "x",
                                        "primary_location": "a.py:1",
                                        "attribution": "introduced",
                                        "trigger": "import",
                                        "expected": "safe value",
                                        "actual": "x = 1 / 0 crashes",
                                        "impact": "ZeroDivisionError",
                                        "suggested_fix": "Use 2",
                                        "regression_test": "test import",
                                        "evidence_refs": [
                                            {
                                                "repository_id": "owner/repo",
                                                "commit_sha": "head-1",
                                                "path": "a.py",
                                                "start_line": 1,
                                                "end_line": 1,
                                                "quote": "x = 1 / 0",
                                            }
                                        ],
                                    }
                                ],
                                "limitations": [],
                                "refused": False,
                            },
                        )
                    ]
                )

            return FunctionModel(fn)

        settings = _settings(review_engine="pydantic_ai", publication_mode="approval")
        scope = Scope(installation_id=1, repository_id="owner/repo", pr_number=7)
        snap = Snapshot(scope=scope, base_sha="base-1", merge_base_sha="base-1", head_sha="head-1")
        changes = [
            GitHubChangedFile(filename="a.py", status="modified", additions=1, deletions=1, changes=2, patch="@@ -1 +1 @@\n-x = 1\n+x = 1 / 0\n"),
            GitHubChangedFile(filename="b.py", status="removed", additions=0, deletions=1, changes=1, patch="@@ -1 +0,0 @@\n-y = 1\n"),
        ]
        files = [
            ChangedFile(path="a.py", status="modified", additions=1, deletions=1, patch=changes[0].patch, content="x = 1 / 0\n", base_content="x = 1\n"),
            ChangedFile(path="b.py", status="removed", additions=0, deletions=1, patch=changes[1].patch, content="", base_content="y = 1\n"),
        ]
        expected = {
            "timeout": ("COMMENT", "incomplete"),
            "confirmed": ("REQUEST_CHANGES", "blocked"),
        }
        for case, (exp_event, exp_rec) in expected.items():
            for with_prior_removed in (False, True):
                finding_store = InMemoryFindingStore()
                if with_prior_removed:
                    prior_fp = make_fingerprint("style", "y", "old low note", ["b.py"])
                    from pr_review_agent.findings import Reconciliation

                    await finding_store.save_reconciliation(
                        scope,
                        Reconciliation(
                            findings=[
                                StoredFinding(
                                    finding_id="prior-low-b",
                                    installation_id=1,
                                    repository_id="owner/repo",
                                    pr_number=7,
                                    fingerprint=prior_fp,
                                    category="style",
                                    severity="low",
                                    canonical_symbol="y",
                                    root_cause="old low note",
                                    primary_path="b.py",
                                    display_line=1,
                                    status="open",
                                    first_seen_sha="old",
                                    last_seen_sha="old",
                                )
                            ]
                        ),
                    )
                gh = AsyncMock()
                _configure_fake_gh(gh, settings)
                gh.get_review_manifest = AsyncMock(return_value=(build_manifest(snap, changes, settings), files))
                llm = AsyncMock()
                g = build_pr_review_graph(
                    settings,
                    gh,
                    llm,
                    logging.getLogger("f4"),
                    finding_store=finding_store,
                    pydantic_ai_model=_make_model(case),
                )
                await g.ainvoke(initial_state_from_payload(PullRequestWebhookPayload.model_validate(_pr_payload()), f"f4-{case}-{with_prior_removed}"))
                posted = gh.post_review.await_args.args[3]
                self.assertEqual((posted.event, posted.recommendation), (exp_event, exp_rec), f"{case} prior={with_prior_removed}")
                self.assertIn(posted.recommendation, posted.body)
                if case == "timeout":
                    self.assertIn("verification checks failed", posted.body)

    async def test_f5_insufficient_high_severity_claim_withholds_approval(self):
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        from pydantic_ai.models.function import FunctionModel

        from pr_review_agent.models import PullRequestWebhookPayload

        def _insufficient_model(messages, info):
            tool_name = info.output_tools[0].name if getattr(info, "output_tools", None) else "final_result"
            if "adversarial code review verifier" in str(messages) or "Claim:" in str(messages):
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=tool_name,
                            args={
                                "status": "insufficient",
                                "reason": "Missing caller evidence.",
                                "evidence_refs": [
                                    {"repository_id": "owner/repo", "commit_sha": "head-1", "path": "a.py", "start_line": 1, "end_line": 1, "quote": "x = 2"}
                                ],
                            },
                        )
                    ]
                )
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name=tool_name,
                        args={
                            "summary": "Possible issue.",
                            "candidates": [
                                {
                                    "category": "bug",
                                    "severity": "high",
                                    "affected_symbol": "x",
                                    "primary_location": "a.py:1",
                                    "attribution": "introduced",
                                    "trigger": "call",
                                    "expected": "ok",
                                    "actual": "maybe broken",
                                    "impact": "crash",
                                    "suggested_fix": "",
                                    "regression_test": "",
                                    "evidence_refs": [
                                        {"repository_id": "owner/repo", "commit_sha": "head-1", "path": "a.py", "start_line": 1, "end_line": 1, "quote": "x = 2"}
                                    ],
                                }
                            ],
                            "limitations": [],
                            "refused": False,
                        },
                    )
                ]
            )

        settings = _settings(review_engine="pydantic_ai", publication_mode="approval")
        gh = AsyncMock()
        _configure_fake_gh(gh, settings)
        g = build_pr_review_graph(settings, gh, AsyncMock(), logging.getLogger("f5"), pydantic_ai_model=FunctionModel(_insufficient_model))
        await g.ainvoke(initial_state_from_payload(PullRequestWebhookPayload.model_validate(_pr_payload()), "f5-run"))
        posted = gh.post_review.await_args.args[3]
        self.assertEqual((posted.event, posted.recommendation), ("COMMENT", "attention"))
        self.assertIn("insufficient", posted.body)
        self.assertEqual(posted.comments, [])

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
        from pr_review_agent.policy import resolve_policy

        settings = _settings()
        scope = Scope(installation_id=1, repository_id="owner/repo", pr_number=7)
        snap = Snapshot(scope=scope, base_sha="base-1", merge_base_sha="base-1", head_sha="head-1")
        policy = resolve_policy(scope, base_sha="base-1", service_settings=settings)
        task_store = InMemoryTaskResultStore()
        finding_store = InMemoryFindingStore()
        await task_store.put(
            StoredTaskResult(
                run_id="run-r",
                task_id="file:a.py",
                status="completed",
                result_summary={
                    "identity": {
                        "snapshot": snap.model_dump(mode="json"),
                        "policy": policy.policy_version,
                        "engine": settings.review_engine,
                        "model": settings.review_model,
                    },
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

    async def test_f10_inline_retention_evicts_task_patches_and_settled_intents_but_keeps_ambiguous(self):
        ctx = AppContext(_settings())
        try:
            ctx.job_store._max_retained_records = 1
            _configure_fake_gh(ctx.github_client, ctx.settings, head_sha="head-1")
            ctx.llm_client.chat = AsyncMock(
                side_effect=[
                    json.dumps({"assessment": "APPROVE", "summary": "Safe 1.", "issues": []}),
                    "- clean 1",
                    json.dumps({"assessment": "APPROVE", "summary": "Safe 2.", "issues": []}),
                    "- clean 2",
                ]
            )
            handler = WebhookHandler(ctx)
            r1 = await handler.handle_webhook(_req("pull_request", _pr_payload(head_sha="head-1"), "d-ev1"))
            self.assertEqual(r1.status_code, 200)
            first_run = json.loads(r1.body)["run_id"]
            self.assertTrue(await ctx.task_store.get_all(first_run))

            _configure_fake_gh(ctx.github_client, ctx.settings, head_sha="head-2")
            r2 = await handler.handle_webhook(_req("pull_request", _pr_payload(head_sha="head-2"), "d-ev2"))
            self.assertEqual(r2.status_code, 200)
            second_run = json.loads(r2.body)["run_id"]

            self.assertEqual(await ctx.task_store.get_all(first_run), {})
            self.assertIsNone(await ctx.publication_store.get_by_target(first_run, "review", "summary"))
            self.assertTrue(await ctx.task_store.get_all(second_run))
            self.assertIsNotNone(await ctx.publication_store.get_by_target(second_run, "review", "summary"))

            # Ambiguous intent must survive eviction so lookup-only reconciliation still works.
            from pr_review_agent.publication import PublicationIntent

            await ctx.publication_store.get_or_create_intent(
                PublicationIntent(
                    operation_id="op-amb-keep",
                    run_id="run-amb-keep",
                    kind="reply",
                    target_key="comment:42",
                    installation_id=1,
                    repository_id="owner/repo",
                    pr_number=7,
                    intended_base_sha="base-1",
                    intended_commit_sha="head-2",
                    state="ambiguous",
                )
            )
            await ctx.publication_store.evict_runs({"run-amb-keep"}, include_pending=True)
            self.assertIsNotNone(await ctx.publication_store.get_by_target("run-amb-keep", "reply", "comment:42"))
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

    def test_h1_prior_check_requires_exact_quote_in_short_range(self):
        from pr_review_agent.agents.verifier import PriorFindingCheckVerdict, validate_prior_finding_check

        content = "\n".join(f"line {i}" for i in range(1, 501))
        # Exact quote on line 450 works (beyond the old 400-line prompt cut).
        ok = PriorFindingCheckVerdict(status="fixed", reason="r", start_line=450, end_line=450, quote="line 450")
        self.assertTrue(validate_prior_finding_check(ok, content))
        # Substring of a line is not accepted.
        sub = PriorFindingCheckVerdict(status="fixed", reason="r", start_line=1, end_line=1, quote="line")
        self.assertFalse(validate_prior_finding_check(sub, content))
        # Wide ranges are rejected even with an exact span quote.
        wide = PriorFindingCheckVerdict(
            status="fixed", reason="r", start_line=1, end_line=100,
            quote="\n".join(f"line {i}" for i in range(1, 101)),
        )
        self.assertFalse(validate_prior_finding_check(wide, content))
        outside = PriorFindingCheckVerdict(status="fixed", reason="r", start_line=1, end_line=1, quote="line 1")
        self.assertFalse(validate_prior_finding_check(outside, content, shown=(450, 450)))

    async def test_h2_failed_inline_rerun_keeps_published_review_intent(self):
        from pr_review_agent.models import GitHubIssueComment

        ctx = AppContext(_settings())  # no job_store -> inline execution
        try:
            _configure_fake_gh(ctx.github_client, ctx.settings)
            saved_issues: list[GitHubIssueComment] = []
            list_calls = 0

            async def fake_list_issue(owner, repo, issue_number, token):
                nonlocal list_calls
                list_calls += 1
                if list_calls == 2:  # lookup right after the lost POST ack
                    raise TimeoutError("issue lookup down")
                return list(saved_issues)

            async def fake_post_issue(owner, repo, issue_number, body, token):
                saved_issues.append(
                    GitHubIssueComment(id=9001, body=body, user=GitHubAccount(login="pr-agent[bot]", type="Bot"))
                )
                raise TimeoutError("lost issue comment ack")

            ctx.github_client.list_issue_comments = AsyncMock(side_effect=fake_list_issue)
            ctx.github_client.post_issue_comment = AsyncMock(side_effect=fake_post_issue)
            ctx.llm_client.chat = AsyncMock(
                side_effect=[
                    json.dumps({"assessment": "APPROVE", "summary": "Safe.", "issues": []}), "- clean", "Same answer",
                    json.dumps({"assessment": "APPROVE", "summary": "Safe.", "issues": []}), "- clean", "Same answer",
                ]
            )
            payload = {
                "action": "created",
                "comment": {
                    "id": 55, "body": "/staff-review check auth", "author_association": "OWNER",
                    "updated_at": "2026-12-26T12:00:00Z", "user": {"login": "owner", "type": "User"},
                },
                "issue": {"number": 7, "pull_request": {"url": "https://x", "merged_at": None}},
                "repository": {"name": "repo", "owner": {"login": "owner"}},
                "installation": {"id": 1},
            }
            handler = WebhookHandler(ctx)
            r1 = await handler.handle_webhook(_req("issue_comment", payload, "d-h2"))
            self.assertEqual(r1.status_code, 500)
            # Simulate the review list briefly lagging: the kept published intent is
            # the only proof the review already went out.
            ctx.github_client.list_reviews = AsyncMock(return_value=[])
            r2 = await handler.handle_webhook(_req("issue_comment", payload, "d-h2"))
            self.assertEqual(r2.status_code, 200)
            ctx.github_client.post_review.assert_awaited_once()
            ctx.github_client.post_issue_comment.assert_awaited_once()
            # Retry reuses the saved analysis: one extra call for the answer, not a second review.
            self.assertEqual(ctx.llm_client.chat.await_count, 4)
            self.assertIn("Safe.", ctx.llm_client.chat.await_args.kwargs["messages"][1]["content"])
        finally:
            await ctx.close()

    def test_h3_ghost_user_comments_parse_and_are_skipped(self):
        from pr_review_agent.models import GitHubIssueComment, GitHubReviewComment
        from pr_review_agent.publication import find_matching_remote_issue_comment, find_matching_remote_reply

        issue = GitHubIssueComment.model_validate({"id": 1, "body": "x", "user": None})
        self.assertIsNone(issue.user)
        review_c = GitHubReviewComment.model_validate({"id": 2, "body": "y", "user": None})
        self.assertIsNone(review_c.user)
        ghost = GitHubIssueComment(id=3, body="<!-- pr-review-agent:op=op-1 -->hi", user=None)
        self.assertEqual(find_matching_remote_issue_comment([ghost], operation_id="op-1"), ("none", None))
        ghost_reply = GitHubReviewComment(id=4, body="<!-- pr-review-agent:op=op-1 -->hi", in_reply_to_id=42, user=None)
        self.assertEqual(find_matching_remote_reply([ghost_reply], operation_id="op-1", in_reply_to=42), ("none", None))

    async def test_h4_other_bot_marker_ignored_when_expected_login_set(self):
        from pr_review_agent.models import GitHubIssueComment

        ctx = AppContext(_settings(github_bot_login="staffreview[bot]"))
        try:
            self.assertEqual(ctx.publisher.expected_bot_login, "staffreview[bot]")
            _configure_fake_gh(ctx.github_client, ctx.settings)
            op_id = make_operation_id("run-x", "reply", "issue-comment:55")
            ctx.github_client.list_issue_comments = AsyncMock(return_value=[
                GitHubIssueComment(
                    id=777, body=f"{operation_marker(op_id)}\nspoof",
                    user=GitHubAccount(login="other-app[bot]", type="Bot"),
                )
            ])
            ctx.github_client.post_issue_comment = AsyncMock(return_value=778)
            snap = Snapshot(
                scope=Scope(installation_id=1, repository_id="owner/repo", pr_number=7),
                base_sha="base-1", merge_base_sha="base-1", head_sha="head-1",
            )
            receipt = await ctx.publisher.publish(
                "run-x",
                Decision(coverage="complete", recommendation="no_findings", github_event="COMMENT"),
                review=ReviewOutput(event="COMMENT", body="", comments=[], analyses=[]),
                owner="owner", repo="repo", snapshot=snap, installation_token="tok",
                publication_mode="advisory", kind="reply", target_key="issue-comment:55",
                reply_body="answer", in_reply_to=None,
            )
            self.assertEqual(receipt.state, "published")
            self.assertEqual(receipt.remote_id, "778")  # our own new comment, not the spoof
            ctx.github_client.post_issue_comment.assert_awaited_once()
        finally:
            await ctx.close()


if __name__ == "__main__":
    unittest.main()
