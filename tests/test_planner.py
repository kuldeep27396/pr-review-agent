import unittest

from pr_review_agent.config import Settings
from pr_review_agent.diff import build_manifest
from pr_review_agent.harness import TaskResult, UsageRecord
from pr_review_agent.impact import Impact
from pr_review_agent.models import GitHubChangedFile, Scope, Snapshot
from pr_review_agent.planning import (
    build_specialist_graph,
    evaluate_task_completeness,
    merge_task_results,
    plan,
    select_pilot_budget,
)
from pr_review_agent.source import Symbol


def _manifest(paths: list[str]):
    snap = Snapshot(
        scope=Scope(installation_id=1, repository_id="o/r", pr_number=1),
        base_sha="b",
        merge_base_sha="b",
        head_sha="h",
    )
    changes = [
        GitHubChangedFile(filename=p, status="modified", additions=1, deletions=1, changes=2, patch="@@ -1 +1 @@\n-x=1\n+x=2\n")
        for p in paths
    ]
    return build_manifest(snap, changes, Settings(_env_file=None, max_files_to_review=20))


class PlannerTests(unittest.IsolatedAsyncioTestCase):
    def test_routing_table_local_edit_vs_public_return_change(self):
        mf = _manifest(["calc.py"])
        local_roles = {t.role for t in plan(mf, Impact(has_behavior_change=True), select_pilot_budget(1))}
        self.assertIn("functional", local_roles)
        self.assertIn("testing", local_roles)
        self.assertNotIn("cross_file", local_roles)

        iface_impact = Impact(
            changed_symbols=[Symbol(name="total", path="calc.py", start_line=1, end_line=2, signature_changed=True)],
            affected_caller_paths=["invoice.py"],
            has_interface_change=True,
            has_return_change=True,
        )
        iface_roles = {t.role for t in plan(mf, iface_impact, select_pilot_budget(1))}
        self.assertEqual(iface_roles, {"functional", "cross_file", "testing"})

    def test_pilot_budget_tiers(self):
        self.assertEqual(select_pilot_budget(2).max_model_attempts, 8)
        self.assertEqual(select_pilot_budget(6).max_model_attempts, 25)
        self.assertEqual(select_pilot_budget(15).max_model_attempts, 60)

    def test_missing_required_task_marks_incomplete_and_duplicate_merges_usage(self):
        mf = _manifest(["a.py"])
        tasks = plan(mf, Impact(has_behavior_change=True), select_pilot_budget(1))
        ok, missing, skipped = evaluate_task_completeness(tasks, [])
        self.assertFalse(ok)
        self.assertTrue(missing)
        self.assertTrue(skipped)

        r1 = TaskResult(task_id="t1", status="completed", usage=UsageRecord(requests=1, input_tokens=10, output_tokens=5))
        r2 = TaskResult(task_id="t1", status="completed", usage=UsageRecord(requests=2, input_tokens=20, output_tokens=8))
        r3 = TaskResult(task_id="t0", status="completed", usage=UsageRecord(requests=1))
        merged = merge_task_results([r1, r3], [r2])
        self.assertEqual([r.task_id for r in merged], ["t0", "t1"])
        self.assertEqual(merged[1].usage.requests, 3)

    async def test_langgraph_send_fanout_handles_crash_and_deterministic_order(self):
        mf = _manifest(["b.py", "a.py"])
        tasks = plan(mf, Impact(), select_pilot_budget(2))

        async def runner(task):
            if task.path == "b.py" and task.role == "functional":
                raise RuntimeError("worker crash")
            return TaskResult(task_id=task.task_id, status="completed", covered_hunk_ids=task.hunk_ids)

        graph = build_specialist_graph(runner)
        out = await graph.ainvoke({"tasks": tasks, "results": []})
        results = out["results"]
        self.assertEqual([r.task_id for r in results], sorted(r.task_id for r in results))
        ok, missing, _ = evaluate_task_completeness(tasks, results)
        self.assertFalse(ok)
        self.assertEqual(len(missing), 1)

    async def test_f9_comment_only_skips_testing_and_optional_timeout_preserves_functional_coverage(self):
        import logging
        from unittest.mock import AsyncMock

        from pydantic_ai.messages import ModelResponse, ToolCallPart
        from pydantic_ai.models.function import FunctionModel

        from pr_review_agent.impact import detect_behavior_change
        from pr_review_agent.models import ChangedFile, PullRequestContext, PullRequestWebhookPayload
        from pr_review_agent.pr_review_graph import build_pr_review_graph, initial_state_from_payload

        # Comment-only edit: AST unchanged -> no behavior change -> functional only.
        self.assertFalse(detect_behavior_change("a.py", "# note\nx = 1\n", "# notes\nx = 1\n", "@@ -1 +1 @@\n-# note\n+# notes\n"))
        snap = Snapshot(scope=Scope(installation_id=1, repository_id="o/r", pr_number=1), base_sha="b", merge_base_sha="b", head_sha="h")
        comment_mf = build_manifest(
            snap,
            [GitHubChangedFile(filename="a.py", status="modified", additions=1, deletions=1, changes=2, patch="@@ -1 +1 @@\n-# note\n+# notes\n")],
            Settings(_env_file=None, max_files_to_review=20),
        )
        comment_roles = {t.role for t in plan(comment_mf, Impact(has_behavior_change=False), select_pilot_budget(1))}
        self.assertEqual(comment_roles, {"functional"})

        # Local arithmetic edit -> functional + testing.
        self.assertTrue(detect_behavior_change("a.py", "x = 1\n", "x = 2\n", "@@ -1 +1 @@\n-x = 1\n+x = 2\n"))
        arith_roles = {t.role for t in plan(comment_mf, Impact(has_behavior_change=True), select_pilot_budget(1))}
        self.assertEqual(arith_roles, {"functional", "testing"})

        # Optional testing timeout on behavior-changing patch must preserve complete functional coverage.
        def _run_model(fail_role: str):
            def fn(messages, info):
                prompt = str(messages)
                tool_name = info.output_tools[0].name if getattr(info, "output_tools", None) else "final_result"
                if fail_role == "testing" and "testing" in prompt.lower() and "test gap" in prompt.lower():
                    raise TimeoutError("optional testing timed out")
                if fail_role == "functional" and "functional" in prompt.lower() and "test gap" not in prompt.lower():
                    raise TimeoutError("required functional timed out")
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=tool_name,
                            args={"summary": "Checked.", "candidates": [], "limitations": [], "refused": False},
                        )
                    ]
                )

            return FunctionModel(fn)

        settings = Settings(
            _env_file=None,
            github_app_id="1",
            github_private_key="key",
            github_webhook_secret="secret",
            groq_api_key="gsk-test",
            llm_provider="groq",
            review_engine="pydantic_ai",
            publication_mode="approval",
            enable_incremental_reviews=False,
        )
        change = GitHubChangedFile(filename="a.py", status="modified", additions=1, deletions=1, changes=2, patch="@@ -1 +1 @@\n-x = 1\n+x = 2\n")
        pr_payload = PullRequestWebhookPayload.model_validate(
            {
                "action": "opened",
                "pull_request": {"number": 1, "title": "PR", "head": {"sha": "h", "ref": "f"}, "base": {"sha": "b", "ref": "main"}},
                "repository": {"name": "r", "owner": {"login": "o"}},
                "installation": {"id": 1},
            }
        )
        gh = AsyncMock()
        gh.get_installation_token.return_value = "tok"
        gh.get_pull_request.return_value = PullRequestContext(number=1, title="PR", html_url="https://x", base_sha="b", merge_base_sha="b", head_sha="h", head_ref="f", state="open")
        gh.get_repo_config_text.return_value = None
        gh.list_reviews.return_value = []
        gh.post_review.return_value = 1
        gh.get_review_manifest.return_value = (
            build_manifest(snap, [change], settings),
            [ChangedFile(path="a.py", status="modified", additions=1, deletions=1, patch=change.patch, content="x = 2\n", base_content="x = 1\n")],
        )

        g_opt = build_pr_review_graph(settings, gh, AsyncMock(), logging.getLogger("f9"), pydantic_ai_model=_run_model("testing"))
        await g_opt.ainvoke(initial_state_from_payload(pr_payload, "f9-opt"))
        optional_timeout = gh.post_review.await_args.args[3]
        self.assertEqual(optional_timeout.coverage, "complete")
        self.assertNotIn("required task(s) failed", optional_timeout.body)

        g_req = build_pr_review_graph(settings, gh, AsyncMock(), logging.getLogger("f9"), pydantic_ai_model=_run_model("functional"))
        await g_req.ainvoke(initial_state_from_payload(pr_payload, "f9-req"))
        required_timeout = gh.post_review.await_args.args[3]
        self.assertEqual(required_timeout.recommendation, "incomplete")


if __name__ == "__main__":
    unittest.main()
