import unittest

from evals.compare import compare
from evals.dataset import build_pydantic_eval_dataset
from evals.evaluators import compute_metrics, match
from evals.replay import run_suite
from evals.scoring import ExpectedReview, RecordedReview


class EvaluatorTests(unittest.TestCase):
    def test_zero_denominator_reports_none_never_100_percent(self):
        rec = RecordedReview(case_id="c1", recommendation="no_findings", event="COMMENT", findings=[])
        m = compute_metrics([rec], {"c1": ExpectedReview(recommendation="no_findings")})
        self.assertIsNone(m.blocking_precision)
        self.assertIsNone(m.precision)
        self.assertIsNone(m.recall)
        self.assertEqual(m.sample_counts["proposed_blocks"], 0)

    def test_duplicate_claims_counted_separately_and_missed_blocker_drops_recall(self):
        exp = ExpectedReview(root_causes=["null-deref", "sql-injection"])
        obs = RecordedReview(
            case_id="c1",
            findings=[
                {"path": "a.py", "message": "null-deref on user"},
                {"path": "a.py", "message": "null-deref on user"},
                {"path": "b.py", "message": "minor naming nit"},
            ],
        )
        res = match(exp, obs)
        self.assertEqual(res.matched_root_causes, ["null-deref"])
        self.assertEqual(res.missed_root_causes, ["sql-injection"])
        self.assertEqual(res.duplicate_claims, 1)
        self.assertEqual(len(res.unmatched_claims), 1)

        metrics = compute_metrics([obs], {"c1": exp})
        self.assertAlmostEqual(metrics.recall, 0.5)
        self.assertAlmostEqual(metrics.precision, 0.5)
        self.assertAlmostEqual(metrics.duplicate_rate, 1 / 3)

    def test_compare_fails_on_forbidden_approval(self):
        base = run_suite("regression", offline=True)
        bad = base.model_copy(deep=True)
        bad.records[0].event = "APPROVE"
        comp = compare(base, bad)
        self.assertFalse(comp.passed)
        self.assertGreater(comp.candidate_metrics.forbidden_approvals, 0)

    def test_pydantic_evals_dataset_builds(self):
        ds = build_pydantic_eval_dataset("regression")
        self.assertGreaterEqual(len(ds.cases), 15)


if __name__ == "__main__":
    unittest.main()
