from __future__ import annotations

from typing import Any

from pydantic_ai import Agent, UsageLimits

from pr_review_agent.harness import (
    AgentReviewOutput,
    ReviewDeps,
    ReviewTask,
    TaskResult,
    UsageRecord,
    build_telemetry_hooks,
)

TESTING_INSTRUCTIONS = """
You are a test coverage reviewer.
Identify concrete missing regression tests for changed behavior, boundary conditions, and error paths.
Avoid generic testing advice.
""".strip()


def build_testing_agent(model: Any, deps: ReviewDeps) -> Agent[ReviewDeps, AgentReviewOutput]:
    return Agent(
        model,
        name="testing_reviewer",
        deps_type=ReviewDeps,
        output_type=AgentReviewOutput,
        instructions=TESTING_INSTRUCTIONS,
        retries=1,
        capabilities=[build_telemetry_hooks(deps)],
    )


async def investigate_tests(task: ReviewTask, deps: ReviewDeps, *, model: Any) -> TaskResult:
    agent = build_testing_agent(model, deps)
    try:
        res = await agent.run(
            f"Testing task {task.task_id}\n{task.context_notes}\n\n{task.patch}",
            deps=deps,
            usage_limits=UsageLimits(request_limit=task.budget_requests),
        )
        u = res.usage
        return TaskResult(
            task_id=task.task_id,
            status="completed" if not res.output.refused else "failed",
            covered_hunk_ids=list(task.hunk_ids),
            candidates=res.output.candidates,
            limitations=res.output.limitations,
            reason="" if not res.output.refused else "model_refusal",
            usage=UsageRecord(requests=int(getattr(u, "requests", 0) or 0), input_tokens=int(getattr(u, "input_tokens", 0) or 0), output_tokens=int(getattr(u, "output_tokens", 0) or 0)),
        )
    except Exception as exc:
        return TaskResult(
            task_id=task.task_id,
            status="failed",
            limitations=[type(exc).__name__],
            reason="provider_error",
        )
