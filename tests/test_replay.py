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

    def test_f7_pydantic_ai_replay_actually_invokes_pydantic_ai_engine_and_rejects_bad_engine(self):
        import os
        from unittest.mock import patch

        import evals.replay as replay_mod

        observed_engines: list[str] = []
        orig_build = replay_mod.build_pr_review_graph

        def spy_build(settings, gh, llm, logger, **kwargs):
            observed_engines.append(settings.review_engine)
            orig_chat = llm.chat

            async def wrapped_chat(*args, **chat_kwargs):
                if settings.review_engine == "pydantic_ai":
                    raise AssertionError("legacy LLMClient.chat called during pydantic_ai replay")
                return await orig_chat(*args, **chat_kwargs)

            llm.chat = wrapped_chat
            return orig_build(settings, gh, llm, logger, **kwargs)

        with patch.dict(os.environ, {"REVIEW_ENGINE": "legacy"}, clear=False):
            with patch.object(replay_mod, "build_pr_review_graph", side_effect=spy_build):
                report = replay_mod.run_suite("regression", offline=True, engine="pydantic_ai")

        self.assertTrue(observed_engines)
        self.assertEqual(set(observed_engines), {"pydantic_ai"})
        self.assertEqual(report.failed, 0, f"Failures: {[s for s in report.scorecards if not s.passed]}")
        self.assertEqual(report.forbidden_approvals, 0)
        graph_records = [r for r in report.records if r.case_id in {"caller-return-type-bug", "caller-return-type-safe", "r03-short-boundary-edit"}]
        self.assertTrue(all(r.provider_attempts > 0 for r in graph_records), graph_records)

        with self.assertRaises(ValueError):
            replay_mod.run_suite("regression", offline=True, engine="unsupported")


if __name__ == "__main__":
    unittest.main()
