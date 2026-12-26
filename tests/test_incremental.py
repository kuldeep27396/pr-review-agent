import json
import logging
import unittest
from unittest.mock import AsyncMock

from pr_review_agent.config import Settings
from pr_review_agent.diff import build_manifest
from pr_review_agent.findings import (
    FindingCandidate,
    InMemoryFindingStore,
    ReuseCacheKey,
    TaskOutcome,
    can_reuse_task,
    make_fingerprint,
    reconcile,
)
from pr_review_agent.models import (
    ChangedFile,
    GitHubChangedFile,
    PullRequestContext,
    PullRequestWebhookPayload,
    Scope,
    Snapshot,
)
from pr_review_agent.pr_review_graph import build_pr_review_graph, initial_state_from_payload


def _settings(**overrides) -> Settings:
    defaults = dict(
        _env_file=None,
        github_app_id="1",
        github_private_key="key",
        github_webhook_secret="secret",
        groq_api_key="gsk-test",
        llm_provider="groq",
        publication_mode="advisory",
        enable_incremental_reviews=True,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _payload(head_sha: str) -> PullRequestWebhookPayload:
    return PullRequestWebhookPayload.model_validate(
        {
            "action": "synchronize",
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
    )


class IncrementalFindingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_r06_a_introduces_b_unrelated_c_fixes_across_three_graph_runs(self):
        settings = _settings()
        finding_store = InMemoryFindingStore()
        gh = AsyncMock()
        gh.get_installation_token.return_value = "tok"
        gh.get_repo_config_text.return_value = None
        gh.list_reviews.return_value = []
        gh.post_review.return_value = 1
        llm = AsyncMock()
        graph = build_pr_review_graph(settings, gh, llm, logging.getLogger("inc"), finding_store=finding_store)

        # Commit A: introduces defect in a.py
        snap_a = Snapshot(scope=Scope(installation_id=1, repository_id="owner/repo", pr_number=7), base_sha="base-1", merge_base_sha="base-1", head_sha="sha-A")
        gh.get_pull_request.return_value = PullRequestContext(number=7, title="PR", html_url="https://x", base_sha="base-1", head_sha="sha-A", head_ref="feat")
        gh.get_latest_agent_review_commit.return_value = None
        change_a = GitHubChangedFile(filename="a.py", status="modified", additions=1, deletions=1, changes=2, patch="@@ -1 +1 @@\n-x = 1\n+x = -1\n")
        gh.get_review_manifest.return_value = (build_manifest(snap_a, [change_a], settings), [ChangedFile(path="a.py", status="modified", additions=1, deletions=1, patch=change_a.patch)])
        llm.chat.side_effect = [
            json.dumps({"assessment": "REQUEST_CHANGES", "summary": "Negative charge.", "issues": [{"line": 1, "type": "bug", "severity": "high", "message": "Negative charge amount", "suggestion": "Keep positive"}]}),
            "- Defect found in a.py.",
        ]
        await graph.ainvoke(initial_state_from_payload(_payload("sha-A"), "run-A", run_id="run-A"))
        rev_a = graph.runtime.reviews["run-A"]
        self.assertEqual(rev_a.recommendation, "attention")

        # Commit B: unrelated edit in b.py; defect in a.py must remain open/still_present!
        snap_b = Snapshot(scope=Scope(installation_id=1, repository_id="owner/repo", pr_number=7), base_sha="base-1", merge_base_sha="base-1", head_sha="sha-B")
        gh.get_pull_request.return_value = PullRequestContext(number=7, title="PR", html_url="https://x", base_sha="base-1", head_sha="sha-B", head_ref="feat")
        gh.get_latest_agent_review_commit.return_value = "sha-A"
        gh.compare_filenames.return_value = {"b.py"}
        change_b = GitHubChangedFile(filename="b.py", status="modified", additions=1, deletions=1, changes=2, patch="@@ -1 +1 @@\n-y = 1\n+y = 2\n")
        gh.get_review_manifest.return_value = (build_manifest(snap_b, [change_b], settings), [ChangedFile(path="b.py", status="modified", additions=1, deletions=1, patch=change_b.patch)])
        llm.chat.side_effect = [
            json.dumps({"assessment": "APPROVE", "summary": "b.py safe.", "issues": []}),
            "- b.py safe.",
        ]
        await graph.ainvoke(initial_state_from_payload(_payload("sha-B"), "run-B", run_id="run-B"))
        rev_b = graph.runtime.reviews["run-B"]
        posted_b = gh.post_review.await_args.args[3]
        self.assertNotEqual(rev_b.recommendation, "no_findings")
        self.assertNotEqual(rev_b.event, "APPROVE")
        self.assertIn("Negative charge amount", posted_b.body)
        # Finding #6: Decision table must match reconciled decision, never claim no_findings.
        self.assertNotIn("no_findings", posted_b.body)
        self.assertNotIn("complete review found no remaining issues", posted_b.body.lower())
        self.assertIn("attention", posted_b.body)

        # Commit C: edits a.py with no reported issue -> finding stays needs_verification (finding #10),
        # never silently resolved purely by model omission.
        snap_c = Snapshot(scope=Scope(installation_id=1, repository_id="owner/repo", pr_number=7), base_sha="base-1", merge_base_sha="base-1", head_sha="sha-C")
        gh.get_pull_request.return_value = PullRequestContext(number=7, title="PR", html_url="https://x", base_sha="base-1", head_sha="sha-C", head_ref="feat")
        gh.get_latest_agent_review_commit.return_value = "sha-B"
        gh.compare_filenames.return_value = {"a.py"}
        change_c = GitHubChangedFile(filename="a.py", status="modified", additions=1, deletions=1, changes=2, patch="@@ -1 +1 @@\n-x = -1\n+x = 1\n")
        gh.get_review_manifest.return_value = (build_manifest(snap_c, [change_c], settings), [ChangedFile(path="a.py", status="modified", additions=1, deletions=1, patch=change_c.patch)])
        llm.chat.side_effect = [
            json.dumps({"assessment": "APPROVE", "summary": "Charge fixed.", "issues": []}),
            "- Fix verified.",
        ]
        await graph.ainvoke(initial_state_from_payload(_payload("sha-C"), "run-C", run_id="run-C"))
        rev_c = graph.runtime.reviews["run-C"]
        self.assertEqual(rev_c.recommendation, "incomplete")

        stored = await finding_store.list_findings(snap_c.scope)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0].status, "needs_verification")

        # Explicit resolution evidence closes the finding cleanly.
        resolved_rec = reconcile(
            stored,
            [TaskOutcome(task_id="file:a.py", path="a.py", status="completed", candidates=[])],
            snap_c,
            resolved_fingerprints={stored[0].fingerprint},
        )
        await finding_store.save_reconciliation(snap_c.scope, resolved_rec)
        after = await finding_store.list_findings(snap_c.scope)
        self.assertEqual(after[0].status, "resolved")
        self.assertEqual(after[0].resolution_evidence, "checked_current_implementation")

    async def test_operator_dismissal_and_rename_and_unavailable_compare(self):
        scope = Scope(installation_id=1, repository_id="owner/repo", pr_number=9)
        snap = Snapshot(scope=scope, base_sha="b", merge_base_sha="b", head_sha="h1")
        cand = FindingCandidate(category="bug", severity="high", canonical_symbol="pay", root_cause="wrong sign", primary_path="old_pay.py", display_line=10, evidence_anchors=["old_pay.py"], verified=True)
        rec1 = reconcile([], [TaskOutcome(task_id="t1", path="old_pay.py", status="completed", candidates=[cand])], snap)
        store = InMemoryFindingStore()
        await store.save_reconciliation(scope, rec1)

        # Rename file without resolving defect -> carried with new path.
        snap2 = snap.model_copy(update={"head_sha": "h2"})
        rec2 = reconcile(rec1.findings, [], snap2, renamed_map={"old_pay.py": "new_pay.py"})
        self.assertEqual(rec2.carried_findings[0].primary_path, "new_pay.py")
        self.assertTrue(rec2.has_carried_confirmed_blocker)
        self.assertIn(rec2.carried_findings[0].fingerprint, rec2.suppress_inline_fingerprints)

        # Operator dismissal records actor and reason.
        fid = rec1.findings[0].finding_id
        dismissed = await store.dismiss_finding(scope, fid, "alice", "accepted intentional behavior")
        self.assertEqual(dismissed.status, "dismissed")
        self.assertEqual(dismissed.dismissed_by, "alice")
        events = await store.list_events(scope, fid)
        self.assertTrue(any(e.event_type == "dismissed" and e.actor == "alice" for e in events))

    def test_fingerprint_ignores_line_number_and_reuse_key_validates_all_fields(self):
        fp1 = make_fingerprint("bug", "total", "off by one", ["pricing.py"])
        fp2 = make_fingerprint("BUG", "total ", "off  by one", ["pricing.py"])
        self.assertEqual(fp1, fp2)

        k1 = ReuseCacheKey(source_digest="s1", base_sha="b1", policy_version="p1", prompt_version="pr1", model_version="m1", tool_version="t1")
        self.assertTrue(can_reuse_task(k1, k1.model_copy()))
        self.assertFalse(can_reuse_task(k1, k1.model_copy(update={"model_version": "m2"})))
        self.assertFalse(can_reuse_task(k1, k1.model_copy(update={"policy_version": "p2"})))
        self.assertFalse(can_reuse_task(None, k1))

    async def test_f6_needs_verification_preserved_across_unrelated_push_and_resolves_with_evidence(self):
        settings = _settings()
        finding_store = InMemoryFindingStore()
        gh = AsyncMock()
        gh.get_installation_token.return_value = "tok"
        gh.get_repo_config_text.return_value = None
        gh.list_reviews.return_value = []
        gh.post_review.return_value = 1
        llm = AsyncMock()
        graph = build_pr_review_graph(settings, gh, llm, logging.getLogger("f6"), finding_store=finding_store)

        scope = Scope(installation_id=1, repository_id="owner/repo", pr_number=7)
        # Branch 1: A introduces verified high finding -> B/C omit without evidence -> D unrelated stays pending.
        cand = FindingCandidate(
            category="bug",
            severity="high",
            canonical_symbol="charge",
            root_cause="negative charge",
            primary_path="a.py",
            display_line=1,
            evidence_anchors=["a.py"],
            verified=True,
        )
        on_a = reconcile([], [TaskOutcome(task_id="t1", path="a.py", status="completed", candidates=[cand])], Snapshot(scope=scope, base_sha="base-1", merge_base_sha="base-1", head_sha="A"))
        on_b = reconcile(on_a.findings, [TaskOutcome(task_id="t2", path="a.py", status="completed", candidates=[])], Snapshot(scope=scope, base_sha="base-1", merge_base_sha="base-1", head_sha="B"))
        on_c = reconcile(on_b.findings, [TaskOutcome(task_id="t3", path="a.py", status="completed", candidates=[])], Snapshot(scope=scope, base_sha="base-1", merge_base_sha="base-1", head_sha="C"))
        on_d = reconcile(on_c.findings, [TaskOutcome(task_id="t4", path="b.py", status="completed", candidates=[])], Snapshot(scope=scope, base_sha="base-1", merge_base_sha="base-1", head_sha="D"))
        self.assertEqual(on_d.findings[0].status, "needs_verification")
        self.assertEqual(on_d.findings[0].last_seen_sha, "A")
        self.assertTrue(on_d.has_uncertain_prior_blocker)
        self.assertFalse(on_d.has_carried_confirmed_blocker)

        # Branch 2: Graph run A -> B unrelated -> C explicitly checked and verified fixed (legacy engine).
        snap_a = Snapshot(scope=scope, base_sha="base-1", merge_base_sha="base-1", head_sha="A")
        gh.get_pull_request.return_value = PullRequestContext(number=7, title="PR", html_url="https://x", base_sha="base-1", head_sha="A", head_ref="feat")
        gh.get_latest_agent_review_commit.return_value = None
        change_a = GitHubChangedFile(filename="a.py", status="modified", additions=1, deletions=1, changes=2, patch="@@ -1 +1 @@\n-x = 1\n+x = -1\n")
        gh.get_review_manifest.return_value = (
            build_manifest(snap_a, [change_a], settings),
            [ChangedFile(path="a.py", status="modified", additions=1, deletions=1, patch=change_a.patch, content="x = -1\n")],
        )
        llm.chat.side_effect = [
            json.dumps({"assessment": "REQUEST_CHANGES", "summary": "Neg.", "issues": [{"line": 1, "type": "bug", "severity": "high", "message": "negative charge", "suggestion": "clamp"}]}),
            "- issue found",
        ]
        await graph.ainvoke(initial_state_from_payload(_payload("A"), "f6-A", run_id="f6-A"))

        snap_b = snap_a.model_copy(update={"head_sha": "B"})
        gh.get_pull_request.return_value = PullRequestContext(number=7, title="PR", html_url="https://x", base_sha="base-1", head_sha="B", head_ref="feat")
        gh.get_latest_agent_review_commit.return_value = "A"
        gh.compare_filenames.return_value = {"b.py"}
        change_b = GitHubChangedFile(filename="b.py", status="modified", additions=1, deletions=1, changes=2, patch="@@ -1 +1 @@\n-y = 1\n+y = 2\n")
        gh.get_review_manifest.return_value = (
            build_manifest(snap_b, [change_b], settings),
            [ChangedFile(path="b.py", status="modified", additions=1, deletions=1, patch=change_b.patch, content="y = 2\n")],
        )
        llm.chat.side_effect = [
            json.dumps({"assessment": "APPROVE", "summary": "ok", "issues": []}),
            "- ok",
        ]
        await graph.ainvoke(initial_state_from_payload(_payload("B"), "f6-B", run_id="f6-B"))

        snap_c = snap_a.model_copy(update={"head_sha": "C"})
        gh.get_pull_request.return_value = PullRequestContext(number=7, title="PR", html_url="https://x", base_sha="base-1", head_sha="C", head_ref="feat")
        gh.get_latest_agent_review_commit.return_value = "B"
        gh.compare_filenames.return_value = {"a.py"}
        change_c = GitHubChangedFile(filename="a.py", status="modified", additions=1, deletions=1, changes=2, patch="@@ -1 +1 @@\n-x = -1\n+x = max(0, x)\n")
        gh.get_review_manifest.return_value = (
            build_manifest(snap_c, [change_c], settings),
            [ChangedFile(path="a.py", status="modified", additions=1, deletions=1, patch=change_c.patch, content="x = max(0, x)\n")],
        )
        llm.chat.side_effect = [
            json.dumps({"assessment": "APPROVE", "summary": "clean", "issues": []}),
            "- clean",
            json.dumps({"status": "fixed", "reason": "Clamped to non-negative.", "start_line": 1, "end_line": 1, "quote": "x = max(0, x)"}),
        ]
        await graph.ainvoke(initial_state_from_payload(_payload("C"), "f6-C", run_id="f6-C"))
        after_c = await finding_store.list_findings(scope)
        self.assertEqual(after_c[0].status, "resolved")
        self.assertEqual(after_c[0].resolved_sha, "C")
        events = await finding_store.list_events(scope, after_c[0].finding_id)
        resolved_events = [e for e in events if e.event_type == "resolved"]
        self.assertEqual(len(resolved_events), 1)
        self.assertNotIn("x = max(0, x)", json.dumps(resolved_events[0].details))

    async def test_f6_bad_quote_or_pydantic_ai_reverification_never_uses_legacy_llm(self):
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        from pydantic_ai.models.function import FunctionModel

        from pr_review_agent.findings import Reconciliation, StoredFinding

        settings = _settings(review_engine="pydantic_ai", enable_incremental_reviews=False)
        scope = Scope(installation_id=1, repository_id="owner/repo", pr_number=7)
        fp = make_fingerprint("bug", "x", "negative charge", ["a.py"])
        finding_store = InMemoryFindingStore()
        await finding_store.save_reconciliation(
            scope,
            Reconciliation(
                findings=[
                    StoredFinding(
                        finding_id="prior-1",
                        installation_id=1,
                        repository_id="owner/repo",
                        pr_number=7,
                        fingerprint=fp,
                        category="bug",
                        severity="high",
                        canonical_symbol="x",
                        root_cause="negative charge",
                        primary_path="a.py",
                        display_line=1,
                        status="needs_verification",
                        verified=True,
                        first_seen_sha="A",
                        last_seen_sha="A",
                    )
                ]
            ),
        )

        def fake_pai(messages, info):
            tool_name = info.output_tools[0].name if getattr(info, "output_tools", None) else "final_result"
            if "prior review finding" in str(messages).lower():
                # Return a fabricated quote not in file content -> must NOT resolve.
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=tool_name,
                            args={"status": "fixed", "reason": "Claimed fix", "start_line": 1, "end_line": 1, "quote": "NON_EXISTENT_LINE"},
                        )
                    ]
                )
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name=tool_name,
                        args={"summary": "Checked.", "candidates": [], "limitations": [], "refused": False},
                    )
                ]
            )

        gh = AsyncMock()
        gh.get_installation_token.return_value = "tok"
        gh.get_repo_config_text.return_value = None
        gh.list_reviews.return_value = []
        gh.post_review.return_value = 2
        snap = Snapshot(scope=scope, base_sha="base-1", merge_base_sha="base-1", head_sha="C")
        gh.get_pull_request.return_value = PullRequestContext(number=7, title="PR", html_url="https://x", base_sha="base-1", head_sha="C", head_ref="feat")
        change = GitHubChangedFile(filename="a.py", status="modified", additions=1, deletions=1, changes=2, patch="@@ -1 +1 @@\n-x = -1\n+x = max(0, x)\n")
        gh.get_review_manifest.return_value = (
            build_manifest(snap, [change], settings),
            [ChangedFile(path="a.py", status="modified", additions=1, deletions=1, patch=change.patch, content="x = max(0, x)\n")],
        )
        llm = AsyncMock(side_effect=AssertionError("legacy LLM must not be called in pydantic_ai mode"))
        graph = build_pr_review_graph(settings, gh, llm, logging.getLogger("f6pai"), finding_store=finding_store, pydantic_ai_model=FunctionModel(fake_pai))
        await graph.ainvoke(initial_state_from_payload(_payload("C"), "f6-pai-badquote"))
        llm.chat.assert_not_awaited()
        stored = await finding_store.list_findings(scope)
        self.assertEqual(stored[0].status, "needs_verification")

    async def test_h6_prior_finding_checks_capped_per_run(self):
        from pydantic_ai.messages import ModelResponse, ToolCallPart
        from pydantic_ai.models.function import FunctionModel

        from pr_review_agent.findings import Reconciliation, StoredFinding

        settings = _settings(review_engine="pydantic_ai", enable_incremental_reviews=False)
        scope = Scope(installation_id=1, repository_id="owner/repo", pr_number=7)
        finding_store = InMemoryFindingStore()
        await finding_store.save_reconciliation(
            scope,
            Reconciliation(findings=[
                StoredFinding(
                    finding_id=f"prior-{i}", installation_id=1, repository_id="owner/repo", pr_number=7,
                    fingerprint=make_fingerprint("bug", "x", f"issue {i}", ["a.py"]),
                    category="bug", severity="high", canonical_symbol="x", root_cause=f"issue {i}",
                    primary_path="a.py", display_line=1, status="needs_verification", verified=True,
                    first_seen_sha="A", last_seen_sha="A",
                )
                for i in range(6)
            ]),
        )
        prior_calls = 0

        def fake_pai(messages, info):
            nonlocal prior_calls
            tool_name = info.output_tools[0].name if getattr(info, "output_tools", None) else "final_result"
            if "prior review finding" in str(messages).lower():
                prior_calls += 1
                return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args={
                    "status": "unknown", "reason": "cannot tell", "start_line": 1, "end_line": 1, "quote": "",
                })])
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args={
                "summary": "Checked.", "candidates": [], "limitations": [], "refused": False,
            })])

        gh = AsyncMock()
        gh.get_installation_token.return_value = "tok"
        gh.get_repo_config_text.return_value = None
        gh.list_reviews.return_value = []
        gh.post_review.return_value = 3
        gh.get_pull_request.return_value = PullRequestContext(number=7, title="PR", html_url="https://x", base_sha="base-1", head_sha="C", head_ref="feat")
        snap = Snapshot(scope=scope, base_sha="base-1", merge_base_sha="base-1", head_sha="C")
        change = GitHubChangedFile(filename="a.py", status="modified", additions=1, deletions=1, changes=2, patch="@@ -1 +1 @@\n-x = -1\n+x = max(0, x)\n")
        gh.get_review_manifest.return_value = (
            build_manifest(snap, [change], settings),
            [ChangedFile(path="a.py", status="modified", additions=1, deletions=1, patch=change.patch, content="x = max(0, x)\n")],
        )
        graph = build_pr_review_graph(settings, gh, AsyncMock(), logging.getLogger("h6"), finding_store=finding_store, pydantic_ai_model=FunctionModel(fake_pai))
        await graph.ainvoke(initial_state_from_payload(_payload("C"), "h6-run"))
        self.assertEqual(prior_calls, 5)
        stored = await finding_store.list_findings(scope)
        self.assertEqual(len(stored), 6)
        self.assertTrue(all(f.status == "needs_verification" for f in stored))

    def test_h7_prior_check_order_rotates_with_head(self):
        from pr_review_agent.pr_review_graph import _prior_check_order

        ids = [f"f{i}" for i in range(6)]
        firsts = {_prior_check_order(ids, seed)[0] for seed in ("A", "B", "C", "D", "E", "F")}
        self.assertGreater(len(firsts), 1)
        self.assertEqual(_prior_check_order(ids, "A"), _prior_check_order(ids, "A"))


if __name__ == "__main__":
    unittest.main()
