import asyncio
import json
import unittest

from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel

from pr_review_agent.agents.functional import investigate
from pr_review_agent.harness import ReviewDeps, ReviewTask, SharedRunBudget
from pr_review_agent.models import Scope, Snapshot


def _make_deps(source: str = "def price():\n    return 100\n", allowed_providers=("groq", "openai"), max_attempts=8) -> ReviewDeps:
    scope = Scope(installation_id=1, repository_id="owner/repo", pr_number=7)
    snap = Snapshot(scope=scope, base_sha="base1", merge_base_sha="base1", head_sha="head1")
    return ReviewDeps(
        scope=scope,
        snapshot=snap,
        budget=SharedRunBudget(max_model_attempts=max_attempts),
        allowed_providers=allowed_providers,
        pinned_sources={("head1", "pricing.py"): source},
    )


def _make_task(task_id: str = "t1", budget_requests: int = 3) -> ReviewTask:
    return ReviewTask(
        task_id=task_id,
        run_id="run-1",
        role="functional",
        path="pricing.py",
        hunk_ids=["pricing.py#h1"],
        repository_id="owner/repo",
        commit_sha="head1",
        patch="@@ -1,2 +1,2 @@\n def price():\n-    return 50\n+    return 100\n",
        source_excerpt="1: def price():\n2:     return 100",
        budget_requests=budget_requests,
    )


def _output_tool_name(info: AgentInfo) -> str:
    return info.output_tools[0].name


class AgentContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_valid_quote_and_location_accepted(self):
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name=_output_tool_name(info),
                        args={
                            "summary": "Found hardcoded price.",
                            "candidates": [
                                {
                                    "category": "bug",
                                    "severity": "high",
                                    "affected_symbol": "price",
                                    "primary_location": "pricing.py:2",
                                    "evidence_refs": [
                                        {
                                            "repository_id": "owner/repo",
                                            "commit_sha": "head1",
                                            "path": "pricing.py",
                                            "start_line": 2,
                                            "end_line": 2,
                                            "quote": "return 100",
                                        }
                                    ],
                                    "trigger": "price() called",
                                    "expected": "50",
                                    "actual": "100",
                                    "impact": "Double billing",
                                }
                            ],
                            "limitations": [],
                            "refused": False,
                        },
                    )
                ]
            )

        deps = _make_deps()
        result = await investigate(_make_task(), deps, model=FunctionModel(fn))
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(result.candidates), 1)
        self.assertEqual(result.covered_hunk_ids, ["pricing.py#h1"])
        self.assertIsNone(result.usage.estimated_cost_usd)

    async def test_invented_quote_twice_triggers_one_repair_then_fails(self):
        calls = 0

        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            nonlocal calls
            calls += 1
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name=_output_tool_name(info),
                        args={
                            "summary": "Invented defect.",
                            "candidates": [
                                {
                                    "category": "bug",
                                    "severity": "high",
                                    "primary_location": "pricing.py:2",
                                    "evidence_refs": [
                                        {
                                            "repository_id": "owner/repo",
                                            "commit_sha": "head1",
                                            "path": "pricing.py",
                                            "start_line": 2,
                                            "end_line": 2,
                                            "quote": "THIS LINE DOES NOT EXIST",
                                        }
                                    ],
                                }
                            ],
                            "limitations": [],
                            "refused": False,
                        },
                    )
                ]
            )

        deps = _make_deps()
        result = await investigate(_make_task(budget_requests=4), deps, model=FunctionModel(fn))
        self.assertEqual(calls, 2)  # initial + 1 repair
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.reason, "invalid_evidence")

    async def test_model_refusal_classified_distinctly(self):
        def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name=_output_tool_name(info),
                        args={"summary": "Refused.", "candidates": [], "limitations": ["policy refusal"], "refused": True},
                    )
                ]
            )

        result = await investigate(_make_task(), _make_deps(), model=FunctionModel(fn))
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.reason, "model_refusal")

    async def test_tenant_disallows_fallback_zero_calls_to_second_provider(self):
        fb_calls = 0

        def primary(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            raise TimeoutError("primary timed out")

        def fallback(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            nonlocal fb_calls
            fb_calls += 1
            return ModelResponse(parts=[ToolCallPart(tool_name=_output_tool_name(info), args={"summary": "ok", "candidates": [], "limitations": [], "refused": False})])

        deps = _make_deps(allowed_providers=("groq",))
        result = await investigate(
            _make_task(),
            deps,
            model=FunctionModel(primary),
            provider_name="groq",
            fallback_models=[("openai", FunctionModel(fallback))],
        )
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.reason, "deadline")
        self.assertEqual(fb_calls, 0)

    async def test_two_tasks_reserve_last_request_exactly_one_succeeds(self):
        budget = SharedRunBudget(max_model_attempts=1)
        r1, r2 = await asyncio.gather(budget.reserve_request(1), budget.reserve_request(1))
        self.assertEqual([r1, r2].count(True), 1)
        self.assertEqual([r1, r2].count(False), 1)

    async def test_test_model_plumbing_fails_cleanly_on_invalid_evidence_or_succeeds_empty(self):
        tm = TestModel(custom_output_args={"summary": "Safe change.", "candidates": [], "limitations": [], "refused": False})
        result = await investigate(_make_task(), _make_deps(), model=tm)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.candidates, [])


if __name__ == "__main__":
    unittest.main()
