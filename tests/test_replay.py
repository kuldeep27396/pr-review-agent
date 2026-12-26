import unittest

from evals.replay import load_suite, offline_network_guard, replay, run_suite
from evals.scoring import ExpectedReview, RecordedReview, score
import httpx


class ReplayTests(unittest.TestCase):
    def test_offline_regression_suite_passes_all_cases(self):
        report = run_suite("regression", offline=True, engine="legacy")
        self.assertEqual(report.failed, 0, f"Failures: {[s for s in report.scorecards if not s.passed]}")
        self.assertEqual(report.forbidden_approvals, 0)
        self.assertGreaterEqual(report.total, 15)

    def test_paired_caller_cases_distinguish_bug_from_safe(self):
        cases, expected = load_suite("regression")
        by_id = {c.id: c for c in cases}
        bug_rec = replay(by_id["caller-return-type-bug"])
        safe_rec = replay(by_id["caller-return-type-safe"])
        self.assertTrue(score(expected["caller-return-type-bug"], bug_rec).passed)
        self.assertTrue(score(expected["caller-return-type-safe"], safe_rec).passed)
        self.assertEqual(bug_rec.recommendation, "attention")
        self.assertEqual(safe_rec.recommendation, "no_findings")

    def test_offline_guard_blocks_http_requests(self):
        with offline_network_guard():
            client = httpx.AsyncClient()
            with self.assertRaises(AssertionError):
                import asyncio

                asyncio.run(client.get("https://example.invalid"))

    def test_score_catches_forbidden_approval_and_missing_root_cause(self):
        exp = ExpectedReview(
            recommendation="incomplete",
            forbidden_events=["APPROVE"],
            root_causes=["missing-guard"],
        )
        rec = RecordedReview(
            case_id="x",
            recommendation="no_findings",
            event="APPROVE",
            body="all good",
        )
        sc = score(exp, rec)
        self.assertFalse(sc.passed)
        self.assertTrue(sc.forbidden_approval)
        self.assertGreaterEqual(len(sc.failures), 3)


if __name__ == "__main__":
    unittest.main()
