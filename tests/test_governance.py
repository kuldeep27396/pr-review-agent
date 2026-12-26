import logging
import unittest
from unittest.mock import AsyncMock

from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models.function import AgentInfo, FunctionModel

from pr_review_agent.agents.functional import investigate
from pr_review_agent.config import Settings
from pr_review_agent.harness import ReviewDeps, ReviewTask, SharedRunBudget
from pr_review_agent.memory import Actor, InMemoryMemoryStore, MemoryEntry
from pr_review_agent.models import PullRequestContext, ReviewOutput, Scope, Snapshot
from pr_review_agent.policy import Decision, authorize_action, enforce_publication_mode, resolve_policy
from pr_review_agent.publication import InMemoryPublicationStore, Publisher


class GovernanceTests(unittest.IsolatedAsyncioTestCase):
    def test_repo_config_cannot_enable_blocking_or_approval(self):
        base = Settings(_env_file=None, publication_mode="advisory")
        policy = resolve_policy(
            Scope(installation_id=10, repository_id="org/repo", pr_number=1),
            base_sha="base1",
            service_settings=base,
            repo_config_text='[review]\npublication_mode = "approval"\n',
        )
        self.assertEqual(policy.settings.publication_mode, "advisory")
        self.assertFalse(policy.allow_blocking)
        self.assertFalse(policy.allow_auto_approve)
        self.assertEqual(enforce_publication_mode("APPROVE", "advisory"), "COMMENT")
        self.assertEqual(enforce_publication_mode("REQUEST_CHANGES", "blocking", allow_blocking=True), "REQUEST_CHANGES")
        self.assertEqual(enforce_publication_mode("APPROVE", "blocking", allow_blocking=True, allow_auto_approve=False), "COMMENT")
        self.assertIsNone(enforce_publication_mode("COMMENT", "off"))

    def test_authorize_action_denies_cross_installation_and_unauthorized_actors(self):
        base = Settings(_env_file=None, publication_mode="advisory")
        scope = Scope(installation_id=10, repository_id="org/repo", pr_number=1)
        policy = resolve_policy(scope, base_sha="b", service_settings=base)
        policy = policy.model_copy(update={"allowed_repositories": ("org/repo",)})

        self.assertFalse(authorize_action(Scope(installation_id=99, repository_id="org/repo", pr_number=1), Actor(login="admin", authorized=True), "dismiss", policy).allowed)
        self.assertFalse(authorize_action(Scope(installation_id=10, repository_id="org/other", pr_number=1), Actor(login="admin", authorized=True), "dismiss", policy).allowed)
        self.assertFalse(authorize_action(scope, Actor(login="viewer", authorized=False), "policy_change", policy).allowed)
        self.assertTrue(authorize_action(scope, Actor(login="admin", authorized=True), "replay", policy).allowed)

    async def test_org_disallows_external_fallback_primary_fails_zero_fallback_calls(self):
        fb_calls = 0

        def primary(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            raise TimeoutError("primary failed")

        def fallback(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            nonlocal fb_calls
            fb_calls += 1
            raise RuntimeError("must not be called")

        scope = Scope(installation_id=10, repository_id="org/repo", pr_number=1)
        snap = Snapshot(scope=scope, base_sha="b", merge_base_sha="b", head_sha="h")
        deps = ReviewDeps(scope=scope, snapshot=snap, budget=SharedRunBudget(max_model_attempts=4), allowed_providers=("groq",))
        task = ReviewTask(task_id="t1", run_id="r1", path="a.py", patch="@@ -1 +1 @@\n-x\n+y\n")
        res = await investigate(task, deps, model=FunctionModel(primary), provider_name="groq", fallback_models=[("openai", FunctionModel(fallback))])
        self.assertEqual(res.status, "failed")
        self.assertEqual(fb_calls, 0)

    async def test_publish_disabled_mid_run_stores_result_zero_github_writes(self):
        pub_store = InMemoryPublicationStore()
        gh = AsyncMock()
        gh.get_pull_request.return_value = PullRequestContext(
            number=1, title="PR", html_url="https://x", base_sha="b", head_sha="h", head_ref="f", state="open"
        )
        publisher = Publisher(gh, pub_store, logging.getLogger("gov"))
        scope = Scope(installation_id=10, repository_id="org/repo", pr_number=1)
        snap = Snapshot(scope=scope, base_sha="b", merge_base_sha="b", head_sha="h")
        receipt = await publisher.publish(
            "run-1",
            Decision(coverage="complete", recommendation="no_findings", github_event="COMMENT"),
            review=ReviewOutput(event="COMMENT", body="stored", comments=[], analyses=[]),
            owner="org",
            repo="repo",
            snapshot=snap,
            installation_token="tok",
            publication_mode="advisory",
            emergency_off_check=lambda: True,
        )
        self.assertEqual(receipt.state, "skipped")
        gh.post_review.assert_not_awaited()

    async def test_installation_removed_deletes_scoped_memory(self):
        store = InMemoryMemoryStore()
        await store.add_entry(
            MemoryEntry(installation_id=42, repository_id="a/b", tier="repository", path_glob="**", rule_key="k", content="rule", provenance="doc", approved_by="admin")
        )
        removed = await store.delete_installation(42)
        self.assertEqual(removed, 1)


if __name__ == "__main__":
    unittest.main()
