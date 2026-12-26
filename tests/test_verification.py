import json
import logging
import unittest
from unittest.mock import AsyncMock

from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from pr_review_agent.agents.verifier import verify
from pr_review_agent.config import Settings
from pr_review_agent.harness import EvidenceRef, FindingCandidateV2, ReviewDeps, SharedRunBudget
from pr_review_agent.impact import ContextBundle
from pr_review_agent.models import ChangedFile, PullRequestContext, Scope, Snapshot
from pr_review_agent.review import ReviewService
from pr_review_agent.verification import VerifiedFinding, rank, render_concise_review


def _candidate(severity: str, path: str, line: int, *, attribution: str = "introduced", actual: str = "defect", symbol: str = "fn") -> FindingCandidateV2:
    return FindingCandidateV2(
        category="bug",
        severity=severity,
        affected_symbol=symbol,
        primary_location=f"{path}:{line}",
        evidence_refs=[EvidenceRef(repository_id="o/r", commit_sha="h1", path=path, start_line=line, end_line=line, quote="x = 1")],
        trigger="total == 1000",
        expected="1000",
        actual=actual,
        suggested_fix="restore strict <",
        regression_test="check 999, 1000, 1001",
        attribution=attribution,
    )


class VerificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_r09_legacy_inline_priority_gives_slot_to_high_severity_issue(self):
        settings = Settings(_env_file=None, max_comments_per_review=1, post_review_summary=True)
        model = AsyncMock()
        model.chat.side_effect = [
            json.dumps(
                {
                    "assessment": "COMMENT",
                    "summary": "Two issues.",
                    "issues": [
                        {"line": 1, "type": "maintainability", "severity": "low", "message": "Low issue first", "suggestion": "x"},
                        {"line": 2, "type": "security", "severity": "high", "message": "High blocker second", "suggestion": "fix"},
                    ],
                }
            ),
            "- High blocker prioritized.",
        ]
        service = ReviewService(settings, model, logging.getLogger("ver"))
        file = ChangedFile(path="auth.py", status="modified", additions=2, deletions=2, patch="@@ -1,2 +1,2 @@\n-a\n-b\n+low = 1\n+high = 2\n")
        pr = PullRequestContext(number=1, title="Auth", html_url="https://x", head_sha="h1", head_ref="f")
        result = await service.review_pull_request([file], pr)
        self.assertEqual(len(result.comments), 1)
        self.assertIn("High blocker second", result.comments[0].body)
        self.assertEqual(result.comments[0].line, 2)

    def test_rank_merges_duplicates_prioritizes_blocker_and_preserves_summary_blockers(self):
        low = VerifiedFinding(candidate=_candidate("low", "a.py", 1, actual="minor", symbol="s1"), status="confirmed", reason="ok", evidence_valid=True, path="a.py", line=1)
        high = VerifiedFinding(candidate=_candidate("high", "a.py", 2, actual="wrong discount", symbol="s2"), status="confirmed", reason="proven", evidence_valid=True, path="a.py", line=2)
        dup = VerifiedFinding(candidate=_candidate("high", "a.py", 2, actual="wrong discount", symbol="s2"), status="confirmed", reason="dup", evidence_valid=True, path="a.py", line=2)
        pre = VerifiedFinding(candidate=_candidate("high", "a.py", 3, attribution="pre_existing", actual="old bug", symbol="s3"), status="pre_existing", reason="old", evidence_valid=True, path="a.py", line=3)

        plan = rank([low, high, dup, pre], inline_limit=1, patches_by_path={"a.py": "@@ -1,3 +1,3 @@\n+x=1\n+y=2\n+z=3\n"})
        self.assertEqual(len(plan.inline_comments), 1)
        self.assertEqual(plan.inline_comments[0].line, 2)
        self.assertEqual(len(plan.summary_blockers), 1)
        self.assertEqual(len(plan.deduped_duplicates), 1)
        self.assertEqual(len(plan.uncertain_or_preexisting), 1)
        self.assertFalse(pre.qualifies_for_blocking)

        rendered = render_concise_review(recommendation="blocked", coverage="complete", plan=plan)
        self.assertIn("Blocking Findings", rendered)
        self.assertNotIn("```mermaid", rendered)

    async def test_verifier_failure_marks_verifier_failed_and_insufficient(self):
        def broken(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            raise TimeoutError("verifier timed out")

        scope = Scope(installation_id=1, repository_id="o/r", pr_number=1)
        snap = Snapshot(scope=scope, base_sha="b", merge_base_sha="b", head_sha="h1")
        deps = ReviewDeps(scope=scope, snapshot=snap, budget=SharedRunBudget(max_model_attempts=5, reserved_for_verification=2), pinned_sources={("h1", "a.py"): "x = 1\n"})
        verified = await verify(_candidate("high", "a.py", 1), ContextBundle(snapshot_head_sha="h1"), deps=deps, model=FunctionModel(broken))
        self.assertTrue(verified.verifier_failed)
        self.assertEqual(verified.status, "insufficient")
        self.assertFalse(verified.qualifies_for_blocking)


if __name__ == "__main__":
    unittest.main()
