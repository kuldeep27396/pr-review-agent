import json
import logging
import unittest
from unittest.mock import AsyncMock, MagicMock

from pr_review_agent.config import Settings
from pr_review_agent.diff import build_manifest
from pr_review_agent.github import GitHubClient
from pr_review_agent.models import (
    ChangedFile,
    GitHubChangedFile,
    PullRequestContext,
    PullRequestWebhookPayload,
    Scope,
    Snapshot,
)
from pr_review_agent.pr_review_graph import (
    PRReviewGraphState,
    build_pr_review_graph,
    initial_state_from_payload,
)
from pr_review_agent.review import ReviewService


def _settings(**overrides) -> Settings:
    defaults = dict(
        _env_file=None,
        github_app_id="1",
        github_private_key="key",
        github_webhook_secret="secret",
        groq_api_key="gsk-test",
        llm_provider="groq",
        post_review_summary=True,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _file(path: str = "price.py", patch: str = "@@ -0,0 +1 @@\n+price = 100") -> ChangedFile:
    return ChangedFile(path=path, status="added", additions=1, deletions=0, patch=patch)


def _pr() -> PullRequestContext:
    return PullRequestContext(
        number=7,
        title="Pricing",
        html_url="https://example.org/7",
        head_sha="abc",
        head_ref="feature",
    )


def _payload() -> PullRequestWebhookPayload:
    return PullRequestWebhookPayload.model_validate(
        {
            "action": "opened",
            "pull_request": {
                "number": 7,
                "title": "Pricing",
                "body": "Updates pricing",
                "html_url": "https://example.org/7",
                "head": {"sha": "abc", "ref": "feature"},
            },
            "repository": {"name": "repo", "owner": {"login": "owner"}},
            "installation": {"id": 99},
        }
    )


class VerdictTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_never_approves(self):
        model = AsyncMock()
        model.chat.side_effect = TimeoutError("simulated provider timeout")
        service = ReviewService(
            Settings(_env_file=None, post_review_summary=True),
            model,
            logging.getLogger("review-test"),
        )
        file = ChangedFile(
            path="price.py",
            status="added",
            additions=1,
            deletions=0,
            patch="@@ -0,0 +1 @@\n+price = 100",
        )
        pr = PullRequestContext(
            number=7,
            title="Pricing",
            html_url="https://example.org/7",
            head_sha="abc",
            head_ref="feature",
        )
        result = await service.review_pull_request([file], pr)
        self.assertIsNotNone(result)
        self.assertEqual(result.event, "COMMENT")
        self.assertEqual(result.coverage, "none")
        self.assertNotIn("ready to merge", result.body.lower())

    async def test_one_success_plus_one_timeout_is_partial_incomplete(self):
        clean_json = json.dumps({"assessment": "APPROVE", "summary": "Safe change.", "issues": []})
        model = AsyncMock()
        model.chat.side_effect = [
            clean_json,
            TimeoutError("timeout on second file"),
            "- Incomplete review summary.",
        ]
        service = ReviewService(_settings(), model, logging.getLogger("review-test"))
        result = await service.review_pull_request([_file("a.py"), _file("b.py")], _pr())
        self.assertIsNotNone(result)
        self.assertEqual(result.coverage, "partial")
        self.assertEqual(result.recommendation, "incomplete")
        self.assertEqual(result.event, "COMMENT")
        self.assertNotIn("ready to merge", result.body.lower())

    async def test_invalid_json_empty_object_and_conflicting_verdict_fail_after_one_repair(self):
        bad_payloads = [
            "not json at all",
            "{}",
            json.dumps({"assessment": "REQUEST_CHANGES", "summary": "Bad", "issues": []}),
            json.dumps(
                {
                    "assessment": "APPROVE",
                    "summary": "Looks great",
                    "issues": [
                        {
                            "line": 1,
                            "type": "bug",
                            "severity": "high",
                            "message": "Broken calculation",
                            "suggestion": "Fix it",
                        }
                    ],
                }
            ),
            json.dumps(
                {
                    "assessment": "COMMENT",
                    "summary": "Bad line",
                    "issues": [
                        {
                            "line": 0,
                            "type": "bug",
                            "severity": "low",
                            "message": "Line zero should fail",
                            "suggestion": "Fix line",
                        }
                    ],
                }
            ),
            json.dumps(
                {
                    "assessment": "COMMENT",
                    "summary": "Bad label",
                    "issues": [
                        {
                            "line": 1,
                            "type": "style-nit",
                            "severity": "low",
                            "message": "Unknown type",
                            "suggestion": "",
                        }
                    ],
                }
            ),
            json.dumps(
                {
                    "assessment": "COMMENT",
                    "summary": "Blank msg",
                    "issues": [
                        {
                            "line": 1,
                            "type": "bug",
                            "severity": "low",
                            "message": "   ",
                            "suggestion": "",
                        }
                    ],
                }
            ),
            '{"assessment": "COMMENT", "summary": "clipped',
        ]
        for raw in bad_payloads:
            with self.subTest(raw=raw[:40]):
                model = AsyncMock()
                model.chat.side_effect = [raw, raw, "- Summary fallback."]
                service = ReviewService(_settings(), model, logging.getLogger("review-test"))
                result = await service.review_pull_request([_file()], _pr())
                self.assertEqual(model.chat.await_count, 2)  # initial + 1 repair; local summary when none completed
                self.assertEqual(result.coverage, "none")
                self.assertEqual(result.recommendation, "incomplete")
                self.assertEqual(result.event, "COMMENT")
                self.assertNotIn("not json at all", result.body)
                self.assertNotIn("clipped", result.body)

    async def test_repair_succeeds_on_second_attempt(self):
        valid_json = json.dumps({"assessment": "APPROVE", "summary": "Verified safe.", "issues": []})
        model = AsyncMock()
        model.chat.side_effect = ["{}", valid_json, "- Clean review."]
        service = ReviewService(_settings(), model, logging.getLogger("review-test"))
        result = await service.review_pull_request([_file()], _pr())
        self.assertEqual(result.coverage, "complete")
        self.assertEqual(result.recommendation, "no_findings")
        self.assertEqual(result.event, "COMMENT")  # advisory mode never auto-approves

    async def test_low_severity_bug_is_not_request_changes(self):
        low_bug = json.dumps(
            {
                "assessment": "REQUEST_CHANGES",
                "summary": "Minor edge case.",
                "issues": [
                    {
                        "line": 1,
                        "type": "bug",
                        "severity": "low",
                        "message": "Minor edge case in display text.",
                        "suggestion": "Handle empty label.",
                    }
                ],
            }
        )
        model = AsyncMock()
        model.chat.side_effect = [low_bug, "- Minor issue noted."]
        service = ReviewService(_settings(), model, logging.getLogger("review-test"))
        result = await service.review_pull_request([_file()], _pr())
        self.assertEqual(result.recommendation, "attention")
        self.assertEqual(result.event, "COMMENT")

    async def test_empty_provider_message_and_failed_summary_produce_factual_comment(self):
        model = AsyncMock()
        model.chat.side_effect = ["", "", RuntimeError("summary down")]
        service = ReviewService(_settings(), model, logging.getLogger("review-test"))
        result = await service.review_pull_request([_file()], _pr())
        self.assertEqual(result.coverage, "none")
        self.assertEqual(result.recommendation, "incomplete")
        self.assertEqual(result.event, "COMMENT")
        self.assertNotIn("ready to merge", result.body.lower())
        self.assertNotIn("summary down", result.body)

    async def test_zero_active_analyses_still_incomplete_comment(self):
        model = AsyncMock()
        service = ReviewService(_settings(review_simple_changes=False), model, logging.getLogger("review-test"))
        tiny = ChangedFile(
            path="a.py",
            status="modified",
            additions=1,
            deletions=1,
            patch="@@ -1 +1 @@\n-# a\n+# b\n",
        )
        result = await service.review_pull_request([tiny], _pr())
        self.assertIsNotNone(result)
        self.assertEqual(result.event, "COMMENT")
        self.assertNotIn("ready to merge", result.body.lower())

    async def test_graph_posts_incomplete_comment_even_when_post_review_summary_false(self):
        settings = _settings(post_review_summary=False, enable_incremental_reviews=False)
        gh = AsyncMock()
        gh.get_installation_token.return_value = "tok"
        gh.get_pull_request.return_value = _pr()
        gh.get_repo_config_text.return_value = None
        snap = Snapshot(scope=Scope(installation_id=99, repository_id="owner/repo", pr_number=7), base_sha="b", merge_base_sha="b", head_sha="abc")
        manifest = build_manifest(
            snap,
            [GitHubChangedFile(filename="price.py", status="added", additions=1, deletions=0, changes=1, patch="@@ -0,0 +1 @@\n+price = 100")],
            settings,
        )
        gh.get_review_manifest.return_value = (manifest, [_file()])
        gh.list_reviews = AsyncMock(return_value=[])
        gh.post_review = AsyncMock(return_value=101)

        model = AsyncMock()
        model.chat.side_effect = TimeoutError("boom")

        graph = build_pr_review_graph(settings, gh, model, logging.getLogger("graph-test"))
        await graph.ainvoke(initial_state_from_payload(_payload(), "d1"))

        gh.post_review.assert_awaited_once()
        posted = gh.post_review.await_args.args[3]
        self.assertEqual(posted.event, "COMMENT")
        self.assertEqual(posted.coverage, "none")
        self.assertEqual(posted.recommendation, "incomplete")

    async def test_shadow_and_off_modes_suppress_writes_and_repo_cannot_override(self):
        base = _settings(publication_mode="shadow")
        overridden = base.with_overrides({"publication_mode": "advisory"})
        self.assertEqual(overridden.publication_mode, "shadow")

        for mode in ("shadow", "off"):
            settings = _settings(publication_mode=mode, enable_incremental_reviews=False)
            gh = AsyncMock()
            gh.get_installation_token.return_value = "tok"
            gh.get_pull_request.return_value = _pr()
            gh.get_repo_config_text.return_value = '[review]\npublication_mode = "advisory"\n'
            snap = Snapshot(scope=Scope(installation_id=99, repository_id="owner/repo", pr_number=7), base_sha="b", merge_base_sha="b", head_sha="abc")
            manifest = build_manifest(
                snap,
                [GitHubChangedFile(filename="price.py", status="added", additions=1, deletions=0, changes=1, patch="@@ -0,0 +1 @@\n+price = 100")],
                settings,
            )
            gh.get_review_manifest.return_value = (manifest, [_file()])
            gh.post_review = AsyncMock()

            model = AsyncMock()
            model.chat.side_effect = [
                json.dumps({"assessment": "APPROVE", "summary": "ok", "issues": []}),
                "- clean",
            ]
            graph = build_pr_review_graph(settings, gh, model, logging.getLogger("graph-test"))
            await graph.ainvoke(initial_state_from_payload(_payload(), "d2"))
            gh.post_review.assert_not_awaited()

    async def test_github_client_post_review_enforces_advisory_mode(self):
        client = GitHubClient(_settings(publication_mode="advisory"), logging.getLogger("gh-test"))
        fake_response = MagicMock()
        fake_response.json.return_value = {"id": 42}
        client._installation_request = AsyncMock(return_value=fake_response)
        try:
            from pr_review_agent.models import ReviewOutput

            review = ReviewOutput(event="APPROVE", body="clean", comments=[], analyses=[])
            await client.post_review("owner", "repo", 7, review, "tok", "abc")
            sent_payload = client._installation_request.await_args.kwargs["json"]
            self.assertEqual(sent_payload["event"], "COMMENT")
        finally:
            await client.aclose()


if __name__ == "__main__":
    unittest.main()
