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
        local_roles = {t.role for t in plan(mf, Impact(), select_pilot_budget(1))}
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
        tasks = plan(mf, Impact(), select_pilot_budget(1))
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


if __name__ == "__main__":
    unittest.main()
