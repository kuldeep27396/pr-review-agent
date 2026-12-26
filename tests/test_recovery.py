import json
import logging
import unittest
from unittest.mock import AsyncMock

from langgraph.checkpoint.memory import MemorySaver

from pr_review_agent.config import Settings
from pr_review_agent.diff import build_manifest
from pr_review_agent.jobs import AcceptedEvent, InMemoryJobStore
from pr_review_agent.models import (
    ChangedFile,
    GitHubAccount,
    GitHubChangedFile,
    GitHubReviewRecord,
    PullRequestContext,
    PullRequestWebhookPayload,
    ReviewOutput,
    Scope,
    Snapshot,
)
from pr_review_agent.policy import Decision
from pr_review_agent.pr_review_graph import (
    GraphRuntime,
    build_pr_review_graph,
    initial_state_from_payload,
)
from pr_review_agent.publication import (
    InMemoryPublicationStore,
    InMemoryTaskResultStore,
    Publisher,
    StoredTaskResult,
    find_matching_remote_review,
    make_operation_id,
    operation_marker,
)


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


def _payload(head_sha: str = "head-A", base_sha: str = "base-1") -> PullRequestWebhookPayload:
    return PullRequestWebhookPayload.model_validate(
        {
            "action": "opened",
            "pull_request": {
                "number": 7,
                "title": "PR",
                "body": "Body",
                "html_url": "https://example.org/7",
                "head": {"sha": head_sha, "ref": "feat"},
                "base": {"sha": base_sha, "ref": "main"},
            },
            "repository": {"name": "repo", "owner": {"login": "owner"}},
            "installation": {"id": 1},
        }
    )


def _snapshot(head_sha: str = "head-A", base_sha: str = "base-1") -> Snapshot:
    return Snapshot(
        scope=Scope(installation_id=1, repository_id="owner/repo", pr_number=7),
        base_sha=base_sha,
        merge_base_sha=base_sha,
        head_sha=head_sha,
    )


class RecoveryAndReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def test_checkpoint_contains_no_sentinel_tokens_or_source_content(self):
        sentinel_token = "SECRET_GH_TOKEN_SENTINEL_999"
        sentinel_source = "def secret_algorithm(): return 'SENTINEL_SOURCE_888'"
        settings = _settings()
        checkpointer = MemorySaver()
        gh = AsyncMock()
        gh.get_installation_token.return_value = sentinel_token
        gh.get_pull_request.return_value = PullRequestContext(
            number=7, title="Secret", body="", html_url="https://x", base_sha="base-1", head_sha="head-A", head_ref="feat"
        )
        gh.get_repo_config_text.return_value = None
        snap = _snapshot()
        manifest = build_manifest(
            snap,
            [GitHubChangedFile(filename="secret.py", status="added", additions=1, deletions=0, changes=1, patch="@@ -0,0 +1 @@\n+x = 1\n")],
            settings,
        )
        gh.get_review_manifest.return_value = (
            manifest,
            [ChangedFile(path="secret.py", status="added", additions=1, deletions=0, patch="@@ -0,0 +1 @@\n+x = 1\n", content=sentinel_source)],
        )
        gh.list_reviews.return_value = []
        gh.post_review.return_value = 55

        llm = AsyncMock()
        llm.chat.side_effect = [
            json.dumps({"assessment": "APPROVE", "summary": "Safe.", "issues": []}),
            "- clean",
        ]
        graph = build_pr_review_graph(settings, gh, llm, logging.getLogger("rec"), checkpointer=checkpointer)
        await graph.ainvoke(
            initial_state_from_payload(_payload(), "run-cp", run_id="run-cp"),
            config={"configurable": {"thread_id": "run-cp"}},
        )

        tup = checkpointer.get_tuple({"configurable": {"thread_id": "run-cp"}})
        self.assertIsNotNone(tup)
        serialized = json.dumps(tup.checkpoint, default=str)
        self.assertNotIn(sentinel_token, serialized)
        self.assertNotIn(sentinel_source, serialized)
        self.assertNotIn("SENTINEL_SOURCE_888", serialized)
        self.assertNotIn("gsk-test", serialized)

    async def test_resume_skips_already_completed_task_results(self):
        from pr_review_agent.policy import resolve_policy

        settings = _settings()
        snap = _snapshot()
        policy = resolve_policy(snap.scope, base_sha="base-1", service_settings=settings)
        task_store = InMemoryTaskResultStore()
        await task_store.put(
            StoredTaskResult(
                run_id="run-resume",
                task_id="file:already_done.py",
                status="completed",
                result_summary={
                    "identity": {
                        "snapshot": snap.model_dump(mode="json"),
                        "policy": policy.policy_version,
                        "engine": settings.review_engine,
                        "model": settings.review_model,
                    },
                    "assessment": "APPROVE",
                    "issue_count": 0,
                },
            )
        )
        gh = AsyncMock()
        gh.get_installation_token.return_value = "tok"
        gh.get_pull_request.return_value = PullRequestContext(
            number=7, title="PR", body="", html_url="https://x", base_sha="base-1", head_sha="head-A", head_ref="feat"
        )
        gh.get_repo_config_text.return_value = None
        changes = [
            GitHubChangedFile(filename="already_done.py", status="added", additions=1, deletions=0, changes=1, patch="@@ -0,0 +1 @@\n+a = 1\n"),
            GitHubChangedFile(filename="remaining.py", status="added", additions=1, deletions=0, changes=1, patch="@@ -0,0 +1 @@\n+b = 2\n"),
        ]
        manifest = build_manifest(snap, changes, settings)
        gh.get_review_manifest.return_value = (
            manifest,
            [
                ChangedFile(path="already_done.py", status="added", additions=1, deletions=0, patch=changes[0].patch),
                ChangedFile(path="remaining.py", status="added", additions=1, deletions=0, patch=changes[1].patch),
            ],
        )
        gh.list_reviews.return_value = []
        gh.post_review.return_value = 77

        llm = AsyncMock()
        llm.chat.side_effect = [
            json.dumps({"assessment": "APPROVE", "summary": "Remaining safe.", "issues": []}),
            "- done",
        ]
        graph = build_pr_review_graph(
            settings, gh, llm, logging.getLogger("rec"), task_store=task_store, checkpointer=MemorySaver()
        )
        result = await graph.ainvoke(
            initial_state_from_payload(_payload(), "run-resume", run_id="run-resume"),
            config={"configurable": {"thread_id": "run-resume"}},
        )
        # Only 1 file call + 1 summary call (already_done.py was NOT re-reviewed).
        self.assertEqual(llm.chat.await_count, 2)
        self.assertIn("file:already_done.py", result["completed_task_ids"])
        self.assertIn("file:remaining.py", result["completed_task_ids"])

    async def test_lost_response_reconciles_remote_id_without_duplicate_review(self):
        pub_store = InMemoryPublicationStore()
        op_id = make_operation_id("run-1", "review", "summary")
        gh = AsyncMock()
        gh.get_pull_request.return_value = PullRequestContext(
            number=7, title="PR", html_url="https://x", base_sha="base-1", head_sha="head-A", head_ref="feat", state="open"
        )
        # First list_reviews before write finds nothing; post_review raises (lost response);
        # second list_reviews finds the bot's review with matching operation marker and commit.
        gh.list_reviews.side_effect = [
            [],
            [
                GitHubReviewRecord(
                    id=9001,
                    body=f"<!-- pr-review-agent -->\n{operation_marker(op_id)}\nReview body",
                    commit_id="head-A",
                    user=GitHubAccount(login="pr-agent[bot]", type="Bot"),
                )
            ],
        ]
        gh.post_review.side_effect = TimeoutError("connection reset after GitHub accepted")
        publisher = Publisher(gh, pub_store, logging.getLogger("pub"))
        receipt = await publisher.publish(
            "run-1",
            Decision(coverage="complete", recommendation="no_findings", github_event="COMMENT"),
            review=ReviewOutput(event="COMMENT", body="ok", comments=[], analyses=[]),
            owner="owner",
            repo="repo",
            snapshot=_snapshot(),
            installation_token="tok",
            publication_mode="advisory",
        )
        self.assertEqual(receipt.state, "published")
        self.assertEqual(receipt.remote_id, "9001")
        self.assertTrue(receipt.reconciled)

        # Calling publish again must return cached published receipt with zero extra writes.
        gh.post_review.reset_mock()
        receipt2 = await publisher.publish(
            "run-1",
            Decision(coverage="complete", recommendation="no_findings", github_event="COMMENT"),
            review=ReviewOutput(event="COMMENT", body="ok", comments=[], analyses=[]),
            owner="owner",
            repo="repo",
            snapshot=_snapshot(),
            installation_token="tok",
            publication_mode="advisory",
        )
        self.assertEqual(receipt2.remote_id, "9001")
        gh.post_review.assert_not_awaited()

    async def test_commit_b_replaces_a_marks_a_superseded(self):
        pub_store = InMemoryPublicationStore()
        gh = AsyncMock()
        gh.get_pull_request.return_value = PullRequestContext(
            number=7, title="PR", html_url="https://x", base_sha="base-1", head_sha="head-B", head_ref="feat", state="open"
        )
        publisher = Publisher(gh, pub_store, logging.getLogger("pub"))
        receipt = await publisher.publish(
            "run-A",
            Decision(coverage="complete", recommendation="no_findings", github_event="COMMENT"),
            review=ReviewOutput(event="COMMENT", body="old", comments=[], analyses=[]),
            owner="owner",
            repo="repo",
            snapshot=_snapshot(head_sha="head-A"),
            installation_token="tok",
            publication_mode="advisory",
        )
        self.assertEqual(receipt.state, "superseded")
        gh.post_review.assert_not_awaited()

    def test_same_marker_by_other_user_ignored_for_reconciliation(self):
        op_id = "op123"
        reviews = [
            GitHubReviewRecord(
                id=1,
                body=f"{operation_marker(op_id)}\nspoofed",
                commit_id="head-A",
                user=GitHubAccount(login="mallory", type="User"),
            )
        ]
        status, remote_id = find_matching_remote_review(reviews, operation_id=op_id, commit_id="head-A")
        self.assertEqual(status, "none")
        self.assertIsNone(remote_id)

    async def test_reply_and_review_reconcile_independently(self):
        pub_store = InMemoryPublicationStore()
        gh = AsyncMock()
        gh.get_pull_request.return_value = PullRequestContext(
            number=7, title="PR", html_url="https://x", base_sha="base-1", head_sha="head-A", head_ref="feat", state="open"
        )
        gh.list_reviews.return_value = []
        gh.post_review.return_value = 301
        gh.reply_to_review_comment = AsyncMock()
        publisher = Publisher(gh, pub_store, logging.getLogger("pub"))
        dec = Decision(coverage="complete", recommendation="no_findings", github_event="COMMENT")
        rev_rcpt = await publisher.publish(
            "run-both", dec, review=ReviewOutput(event="COMMENT", body="rev", comments=[], analyses=[]),
            owner="owner", repo="repo", snapshot=_snapshot(), installation_token="tok",
            publication_mode="advisory", kind="review", target_key="summary",
        )
        rep_rcpt = await publisher.publish(
            "run-both", dec, review=ReviewOutput(event="COMMENT", body="rev", comments=[], analyses=[]),
            owner="owner", repo="repo", snapshot=_snapshot(), installation_token="tok",
            publication_mode="advisory", kind="reply", target_key="comment:42", reply_body="answer", in_reply_to=42,
        )
        self.assertNotEqual(rev_rcpt.operation_id, rep_rcpt.operation_id)
        self.assertEqual(rev_rcpt.state, "published")
        self.assertEqual(rep_rcpt.state, "published")

    async def test_f8_cancel_at_verifier_saves_specialists_and_verifier_timeout_remains_incomplete(self):
        import asyncio
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        from pydantic_ai.models.function import FunctionModel

        settings = _settings(review_engine="pydantic_ai", publication_mode="approval")
        task_store = InMemoryTaskResultStore()
        specialist_calls = 0
        verifier_calls = 0
        fail_verifier = True

        def make_model():
            def fn(messages, info):
                nonlocal specialist_calls, verifier_calls
                prompt = str(messages)
                tool_name = info.output_tools[0].name if getattr(info, "output_tools", None) else "final_result"
                if "Claim:" in prompt and "Evidence:" in prompt:
                    verifier_calls += 1
                    if fail_verifier:
                        raise TimeoutError("verifier timeout")
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                tool_name=tool_name,
                                args={
                                    "status": "confirmed",
                                    "reason": "Verified bug.",
                                    "evidence_refs": [
                                        {"repository_id": "owner/repo", "commit_sha": "head-A", "path": "a.py", "start_line": 1, "end_line": 1, "quote": "x = 1 / 0"}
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
                                {"repository_id": "owner/repo", "commit_sha": "head-A", "path": "a.py", "start_line": 1, "end_line": 1, "quote": "x = 1 / 0"}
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

        def make_gh():
            gh = AsyncMock()
            gh.get_installation_token.return_value = "tok"
            gh.get_pull_request.return_value = PullRequestContext(
                number=7, title="PR", body="", html_url="https://x", base_sha="base-1", merge_base_sha="base-1", head_sha="head-A", head_ref="feat", state="open"
            )
            gh.get_repo_config_text.return_value = None
            change = GitHubChangedFile(filename="a.py", status="modified", additions=1, deletions=1, changes=2, patch="@@ -1 +1 @@\n-x = 1\n+x = 1 / 0\n")
            gh.get_review_manifest.return_value = (
                build_manifest(_snapshot(), [change], settings),
                [ChangedFile(path="a.py", status="modified", additions=1, deletions=1, patch=change.patch, content="x = 1 / 0\n", base_content="x = 1\n")],
            )
            gh.list_reviews.return_value = []
            gh.post_review.return_value = 88
            return gh

        # Worker A: verifier times out and pre-write lookup fails before publishing.
        gh_a = make_gh()
        gh_a.list_reviews.side_effect = TimeoutError("pre-write lookup failed")
        g_a = build_pr_review_graph(settings, gh_a, AsyncMock(), logging.getLogger("f8a"), task_store=task_store, pydantic_ai_model=make_model())
        with self.assertRaises(TimeoutError):
            await g_a.ainvoke(initial_state_from_payload(_payload(), "f8-run", run_id="f8-run"))
        rows_after_a = await task_store.get_all("f8-run")
        completed_specialist_ids = {k for k in rows_after_a if k.startswith(("functional:", "testing:"))}
        self.assertEqual(len(completed_specialist_ids), 2, f"Expected 2 saved specialists, got {list(rows_after_a.keys())}")
        spec_before = specialist_calls
        ver_before = verifier_calls

        # Worker B: verifier still fails -> MUST NOT repeat specialists, MUST retry verifier, MUST NOT approve.
        gh_b = make_gh()
        g_b = build_pr_review_graph(settings, gh_b, AsyncMock(), logging.getLogger("f8b"), task_store=task_store, pydantic_ai_model=make_model())
        await g_b.ainvoke(initial_state_from_payload(_payload(), "f8-run", run_id="f8-run"))
        self.assertEqual(specialist_calls, spec_before)
        self.assertGreater(verifier_calls, ver_before)
        retried_review = gh_b.post_review.await_args.args[3]
        self.assertNotEqual(retried_review.event, "APPROVE")
        self.assertEqual(retried_review.recommendation, "incomplete")

        # Worker C: verifier now succeeds -> confirms blocker without repeating specialists.
        fail_verifier = False
        gh_c = make_gh()
        g_c = build_pr_review_graph(settings, gh_c, AsyncMock(), logging.getLogger("f8c"), task_store=task_store, publication_store=InMemoryPublicationStore(), pydantic_ai_model=make_model())
        await g_c.ainvoke(initial_state_from_payload(_payload(), "f8-run", run_id="f8-run"))
        self.assertEqual(specialist_calls, spec_before)
        recovered_review = gh_c.post_review.await_args.args[3]
        self.assertEqual((recovered_review.event, recovered_review.recommendation), ("REQUEST_CHANGES", "blocked"))

        # Check unused asyncio import harmlessly referenced if needed.
        self.assertIsNotNone(asyncio)

    async def test_h5_verification_rows_keyed_by_candidate_fingerprint_not_position(self):
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        from pydantic_ai.models.function import FunctionModel

        from pr_review_agent.findings import make_fingerprint
        from pr_review_agent.harness import FindingCandidateV2
        from pr_review_agent.verification import VerifiedFinding

        settings = _settings(review_engine="pydantic_ai", publication_mode="approval")
        task_store = InMemoryTaskResultStore()
        verifier_calls = 0

        def fn(messages, info):
            nonlocal verifier_calls
            prompt = str(messages)
            tool_name = info.output_tools[0].name if getattr(info, "output_tools", None) else "final_result"
            if "Claim:" in prompt and "Evidence:" in prompt:
                verifier_calls += 1
                return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args={
                    "status": "contradicted", "reason": "not a bug", "evidence_refs": [],
                })])
            cands = [] if "test gap" in prompt.lower() else [{
                "category": "bug", "severity": "high", "affected_symbol": "x",
                "primary_location": "a.py:1", "attribution": "introduced",
                "trigger": "import", "expected": "safe", "actual": "div by zero", "impact": "crash",
                "suggested_fix": "use 2", "regression_test": "test import",
                "evidence_refs": [{"repository_id": "owner/repo", "commit_sha": "head-A", "path": "a.py", "start_line": 1, "end_line": 1, "quote": "x = 1 / 0"}],
            }]
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args={
                "summary": "Checked.", "candidates": cands, "limitations": [], "refused": False,
            })])

        def make_gh():
            gh = AsyncMock()
            gh.get_installation_token.return_value = "tok"
            gh.get_pull_request.return_value = PullRequestContext(
                number=7, title="PR", body="", html_url="https://x",
                base_sha="base-1", merge_base_sha="base-1", head_sha="head-A", head_ref="feat", state="open",
            )
            gh.get_repo_config_text.return_value = None
            change = GitHubChangedFile(filename="a.py", status="modified", additions=1, deletions=1, changes=2, patch="@@ -1 +1 @@\n-x = 1\n+x = 1 / 0\n")
            gh.get_review_manifest.return_value = (
                build_manifest(_snapshot(), [change], settings),
                [ChangedFile(path="a.py", status="modified", additions=1, deletions=1, patch=change.patch, content="x = 1 / 0\n", base_content="x = 1\n")],
            )
            gh.list_reviews.return_value = []
            gh.post_review.return_value = 89
            return gh

        # Run once so specialist rows (with the run identity) exist.
        g1 = build_pr_review_graph(settings, make_gh(), AsyncMock(), logging.getLogger("h5a"), task_store=task_store, pydantic_ai_model=FunctionModel(fn))
        await g1.ainvoke(initial_state_from_payload(_payload(), "h5-run", run_id="h5-run"))
        rows = await task_store.get_all("h5-run")
        spec_id = next(k for k in rows if k.startswith("functional:"))
        identity = rows[spec_id].result_summary["identity"]
        cand = FindingCandidateV2.model_validate(rows[spec_id].result_summary["result"]["candidates"][0])
        fp = make_fingerprint(cand.category, cand.affected_symbol, cand.actual or cand.impact or cand.primary_location, [r.path for r in cand.evidence_refs])
        restored_vf = VerifiedFinding(
            candidate=cand, status="contradicted", reason="restored verdict", evidence_refs=[],
            evidence_valid=True, path="a.py", line=1, fingerprint=fp,
        )

        # Old position key must be ignored: verifier runs again. Remove the
        # fingerprint row run 1 saved itself so only the index row is present.
        task_store._rows.pop(("h5-run", f"verify:{spec_id}:{fp}"), None)
        await task_store.put(StoredTaskResult(
            run_id="h5-run", task_id=f"verify:{spec_id}:0", status="completed",
            result_summary={"identity": identity, "verified": restored_vf.model_dump(mode="json")},
        ))
        before = verifier_calls
        g2 = build_pr_review_graph(settings, make_gh(), AsyncMock(), logging.getLogger("h5b"), task_store=task_store, pydantic_ai_model=FunctionModel(fn))
        await g2.ainvoke(initial_state_from_payload(_payload(), "h5-run", run_id="h5-run"))
        self.assertGreater(verifier_calls, before)

        # Fingerprint key restores without a new verifier call.
        await task_store.put(StoredTaskResult(
            run_id="h5-run", task_id=f"verify:{spec_id}:{fp}", status="completed",
            result_summary={"identity": identity, "verified": restored_vf.model_dump(mode="json")},
        ))
        before = verifier_calls
        g3 = build_pr_review_graph(settings, make_gh(), AsyncMock(), logging.getLogger("h5c"), task_store=task_store, pydantic_ai_model=FunctionModel(fn))
        await g3.ainvoke(initial_state_from_payload(_payload(), "h5-run", run_id="h5-run"))
        self.assertEqual(verifier_calls, before)


if __name__ == "__main__":
    unittest.main()
