from __future__ import annotations

from typing import Any

from pydantic_ai import Agent, ModelRetry, RunContext, UsageLimits

from pr_review_agent.harness import (
    AgentReviewOutput,
    ReviewDeps,
    ReviewTask,
    TaskResult,
    UsageRecord,
    build_telemetry_hooks,
    validate_evidence_ref,
)

CROSS_FILE_INSTRUCTIONS = """
You are a cross-file compatibility reviewer.
Verify whether changed signatures, return types, exceptions, or removed symbols break callers or re-exports.
Cite exact EvidenceRef locations from both the defining file and affected caller when reporting a defect.
""".strip()


def build_cross_file_agent(model: Any, deps: ReviewDeps) -> Agent[ReviewDeps, AgentReviewOutput]:
    agent: Agent[ReviewDeps, AgentReviewOutput] = Agent(
        model,
        name="cross_file_reviewer",
        deps_type=ReviewDeps,
        output_type=AgentReviewOutput,
        instructions=CROSS_FILE_INSTRUCTIONS,
        retries=1,
        capabilities=[build_telemetry_hooks(deps)],
    )

    @agent.output_validator
    async def _validate(ctx: RunContext[ReviewDeps], output: AgentReviewOutput) -> AgentReviewOutput:
        if output.refused:
            return output
        for cand in output.candidates:
            for ref in cand.evidence_refs:
                src = await ctx.deps.read_source(ref.commit_sha, ref.path)
                ok, reason = validate_evidence_ref(ref, src)
                if not ok:
                    raise ModelRetry(f"Invalid cross-file evidence: {reason}")
        return output

    return agent


async def investigate_cross_file(task: ReviewTask, deps: ReviewDeps, *, model: Any) -> TaskResult:
    agent = build_cross_file_agent(model, deps)
    try:
        res = await agent.run(
            f"Cross-file task {task.task_id}\n{task.context_notes}\n\n{task.patch}\n\n{task.source_excerpt}",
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
