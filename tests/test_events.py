import hashlib
import hmac
import json
import logging
import os
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError
from starlette.requests import Request

from pr_review_agent.app_context import AppContext
from pr_review_agent.config import Settings
from pr_review_agent.models import (
    GitHubChangedFile,
    IssueCommentWebhookPayload,
    PullRequestContext,
    PullRequestWebhookPayload,
    ReviewCommentWebhookPayload,
    Scope,
    Snapshot,
)
from pr_review_agent.diff import build_manifest
from pr_review_agent.policy import resolve_policy
from pr_review_agent.pr_review_graph import PRReviewGraphState, build_pr_review_graph
from pr_review_agent.webhook_handler import WebhookHandler, route_event


def _settings(**overrides) -> Settings:
    defaults = dict(
        _env_file=None,
        github_app_id="1",
        github_private_key="key",
        github_webhook_secret="secret",
        groq_api_key="gsk-test",
        llm_provider="groq",
        publication_mode="advisory",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _sign(body: bytes, secret: str = "secret") -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _make_request(event: str, payload: dict, delivery: str = "del-1", secret: str = "secret") -> Request:
    body = json.dumps(payload).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"x-github-event", event.encode("utf-8")),
        (b"x-github-delivery", delivery.encode("utf-8")),
        (b"x-hub-signature-256", _sign(body, secret).encode("utf-8")),
    ]

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({"type": "http", "method": "POST", "path": "/webhook", "headers": headers}, receive)


class EventsAndConfigTests(unittest.IsolatedAsyncioTestCase):
    def test_r11_env_example_loads_cleanly_in_isolated_env(self):
        env_path = Path(__file__).resolve().parent.parent / ".env.example"
        with patch.dict(os.environ, {}, clear=True):
            loaded = Settings(_env_file=str(env_path))
        self.assertEqual(loaded.include_patterns, ())
        self.assertIn("*.lock", loaded.exclude_patterns)
        self.assertEqual(loaded.publication_mode, "advisory")

    def test_json_array_csv_env_parsing_still_supported(self):
        with patch.dict(os.environ, {"EXCLUDE_PATTERNS": '["vendor/**", "dist/**"]'}, clear=True):
            loaded = Settings(_env_file=None)
        self.assertEqual(loaded.exclude_patterns, ("vendor/**", "dist/**"))

    def test_numeric_bounds_validation(self):
        with self.assertRaises(ValidationError):
            _settings(request_parallelism=0)
        with self.assertRaises(ValidationError):
            _settings(review_timeout_ms=0)
        with self.assertRaises(ValidationError):
            _settings(max_comments_per_review=-1)
        valid = _settings(max_comments_per_review=0)
        self.assertEqual(valid.max_comments_per_review, 0)

    def test_r13_issue_comment_accepts_merged_at_null(self):
        payload = IssueCommentWebhookPayload.model_validate(
            {
                "action": "created",
                "comment": {
                    "id": 10,
                    "body": "/staff-review explain",
                    "author_association": "MEMBER",
                    "user": {"login": "dev", "type": "User"},
                },
                "issue": {
                    "number": 5,
                    "pull_request": {
                        "url": "https://api.github.com/repos/o/r/pulls/5",
                        "merged_at": None,
                    },
                },
                "repository": {"name": "r", "owner": {"login": "o"}},
                "installation": {"id": 1},
            }
        )
        self.assertIsNotNone(payload.issue.pull_request)
        self.assertEqual(payload.comment.author_association, "MEMBER")

    def test_route_event_matrix(self):
        settings = _settings()

        ordinary_issue = IssueCommentWebhookPayload.model_validate(
            {
                "action": "created",
                "comment": {"id": 1, "body": "/staff-review", "author_association": "OWNER", "user": {"login": "a", "type": "User"}},
                "issue": {"number": 2, "pull_request": None},
                "repository": {"name": "r", "owner": {"login": "o"}},
                "installation": {"id": 1},
            }
        )
        self.assertEqual(route_event(ordinary_issue, settings).action, "skip")

        quoted_cmd = IssueCommentWebhookPayload.model_validate(
            {
                "action": "created",
                "comment": {"id": 2, "body": "> /staff-review\nPlease ignore quoted text.", "author_association": "OWNER", "user": {"login": "a", "type": "User"}},
                "issue": {"number": 2, "pull_request": {"url": "https://x", "merged_at": None}},
                "repository": {"name": "r", "owner": {"login": "o"}},
                "installation": {"id": 1},
            }
        )
        self.assertEqual(route_event(quoted_cmd, settings).action, "skip")

        prose_mention = IssueCommentWebhookPayload.model_validate(
            {
                "action": "created",
                "comment": {"id": 3, "body": "Wait, do not run /staff-review right now.", "author_association": "OWNER", "user": {"login": "a", "type": "User"}},
                "issue": {"number": 2, "pull_request": {"url": "https://x", "merged_at": None}},
                "repository": {"name": "r", "owner": {"login": "o"}},
                "installation": {"id": 1},
            }
        )
        self.assertEqual(route_event(prose_mention, settings).action, "skip")

        unauthorized_rerun = IssueCommentWebhookPayload.model_validate(
            {
                "action": "created",
                "comment": {"id": 4, "body": "/staff-review check", "author_association": "NONE", "user": {"login": "ext", "type": "User"}},
                "issue": {"number": 2, "pull_request": {"url": "https://x", "merged_at": None}},
                "repository": {"name": "r", "owner": {"login": "o"}},
                "installation": {"id": 1},
            }
        )
        self.assertEqual(route_event(unauthorized_rerun, settings).action, "skip")

        authorized_rerun = IssueCommentWebhookPayload.model_validate(
            {
                "action": "edited",
                "comment": {"id": 5, "body": "/staff-review check auth", "author_association": "COLLABORATOR", "user": {"login": "m", "type": "User"}},
                "issue": {"number": 2, "pull_request": {"url": "https://x", "merged_at": None}},
                "repository": {"name": "r", "owner": {"login": "o"}},
                "installation": {"id": 1},
            }
        )
        routed_rerun = route_event(authorized_rerun, settings)
        self.assertEqual(routed_rerun.action, "rerun")
        self.assertEqual(routed_rerun.prompt, "check auth")

        bot_comment = ReviewCommentWebhookPayload.model_validate(
            {
                "action": "created",
                "comment": {"id": 6, "body": "@agent why?", "in_reply_to_id": 100, "user": {"login": "bot", "type": "Bot"}},
                "pull_request": {"number": 2, "head": {"sha": "h", "ref": "f"}},
                "repository": {"name": "r", "owner": {"login": "o"}},
                "installation": {"id": 1},
            }
        )
        self.assertEqual(route_event(bot_comment, settings).action, "skip")

        thread_question = ReviewCommentWebhookPayload.model_validate(
            {
                "action": "created",
                "comment": {"id": 7, "body": "@agent why?", "in_reply_to_id": 100, "user": {"login": "alice", "type": "User"}},
                "pull_request": {"number": 2, "head": {"sha": "h", "ref": "f"}},
                "repository": {"name": "r", "owner": {"login": "o"}},
                "installation": {"id": 1},
            }
        )
        self.assertEqual(thread_question.comment.in_reply_to_id, 100)
        self.assertEqual(route_event(thread_question, settings).action, "answer")

        pr_event = PullRequestWebhookPayload.model_validate(
            {
                "action": "opened",
                "pull_request": {"number": 2, "head": {"sha": "h", "ref": "f"}},
                "repository": {"name": "r", "owner": {"login": "o"}},
                "installation": {"id": 1},
            }
        )
        self.assertEqual(route_event(pr_event, settings).action, "review")

        pr_closed = PullRequestWebhookPayload.model_validate(
            {
                "action": "closed",
                "pull_request": {"number": 2, "head": {"sha": "h", "ref": "f"}},
                "repository": {"name": "r", "owner": {"login": "o"}},
                "installation": {"id": 1},
            }
        )
        self.assertEqual(route_event(pr_closed, settings).action, "skip")

    def test_policy_cannot_weaken_service_hard_limits(self):
        base = _settings(publication_mode="shadow", max_files_to_review=5, max_comments_per_review=4)
        policy = resolve_policy(
            Scope(installation_id=1, repository_id="o/r", pr_number=7),
            base_sha="base-sha",
            service_settings=base,
            repo_config_text=(
                "[review]\n"
                "publication_mode = 'advisory'\n"
                "max_files_to_review = 50\n"
                "max_comments_per_review = 100\n"
            ),
        )
        self.assertEqual(policy.settings.publication_mode, "shadow")
        self.assertEqual(policy.settings.max_files_to_review, 5)
        self.assertEqual(policy.settings.max_comments_per_review, 4)

    async def test_graph_loads_repo_config_from_trusted_base_sha_not_head_sha(self):
        settings = _settings(enable_incremental_reviews=False)
        gh = AsyncMock()
        gh.get_installation_token.return_value = "tok"
        gh.get_pull_request.return_value = PullRequestContext(
            number=7, title="PR", html_url="https://x", base_sha="trusted-base", merge_base_sha="trusted-base", head_sha="untrusted-head", head_ref="feat"
        )
        gh.get_repo_config_text.return_value = None
        snap = Snapshot(scope=Scope(installation_id=1, repository_id="o/r", pr_number=7), base_sha="trusted-base", merge_base_sha="trusted-base", head_sha="untrusted-head")
        gh.get_review_manifest.return_value = (build_manifest(snap, [], settings), [])
        model = AsyncMock()
        graph = build_pr_review_graph(settings, gh, model, logging.getLogger("ev"))
        payload = PullRequestWebhookPayload.model_validate(
            {
                "action": "opened",
                "pull_request": {"number": 7, "head": {"sha": "untrusted-head", "ref": "feat"}},
                "repository": {"name": "r", "owner": {"login": "o"}},
                "installation": {"id": 1},
            }
        )
        await graph.ainvoke(PRReviewGraphState(payload=payload, delivery_id="d"))
        gh.get_repo_config_text.assert_awaited_once_with("o", "r", "trusted-base", "tok")

    async def test_r08_graph_failure_returns_non_success_http_status(self):
        ctx = AppContext(_settings())
        try:
            ctx.pr_review_graph = AsyncMock()
            ctx.pr_review_graph.ainvoke.side_effect = RuntimeError("graph boom")
            handler = WebhookHandler(ctx)
            req = _make_request(
                "pull_request",
                {
                    "action": "opened",
                    "pull_request": {"number": 7, "head": {"sha": "abc", "ref": "feat"}},
                    "repository": {"name": "r", "owner": {"login": "o"}},
                    "installation": {"id": 1},
                },
            )
            resp = await handler.handle_webhook(req)
            self.assertGreaterEqual(resp.status_code, 500)
            self.assertNotEqual(json.loads(resp.body)["status"], "processed")
            self.assertFalse(ctx.is_duplicate_delivery("del-1"))
        finally:
            await ctx.close()


if __name__ == "__main__":
    unittest.main()
