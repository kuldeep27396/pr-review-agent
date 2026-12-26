from __future__ import annotations

import asyncio
from typing import Any

from pydantic_ai import Agent, ModelRetry, RunContext, UsageLimits
from pydantic_ai.exceptions import UnexpectedModelBehavior, UsageLimitExceeded

from pr_review_agent.harness import (
    AgentReviewOutput,
    ReviewDeps,
    ReviewTask,
    TaskFailureReason,
    TaskResult,
    UsageRecord,
    build_telemetry_hooks,
    validate_evidence_ref,
)

FUNCTIONAL_INSTRUCTIONS = """
You are a senior software engineer reviewing a pull request diff.
Report only consequential, verifiable defects grounded in the pinned source revision.
Every candidate must include at least one exact EvidenceRef whose line range and quote match the pinned source.
If you cannot complete the review safely, state why in limitations or set refused=true.
""".strip()


def build_functional_agent(model: Any, deps: ReviewDeps) -> Agent[ReviewDeps, AgentReviewOutput]:
    agent: Agent[ReviewDeps, AgentReviewOutput] = Agent(
        model,
        name="functional_reviewer",
        deps_type=ReviewDeps,
        output_type=AgentReviewOutput,
        instructions=FUNCTIONAL_INSTRUCTIONS,
        retries=1,
        capabilities=[build_telemetry_hooks(deps)],
    )

    @agent.output_validator
    async def _validate_evidence(ctx: RunContext[ReviewDeps], output: AgentReviewOutput) -> AgentReviewOutput:
        if output.refused:
            return output
        for candidate in output.candidates:
            for ref in candidate.evidence_refs:
                source_text = await ctx.deps.read_source(ref.commit_sha, ref.path)
                ok, reason = validate_evidence_ref(ref, source_text)
                if not ok:
                    ctx.deps.record_trace("evidence_rejected", path=ref.path, reason=reason)
                    raise ModelRetry(f"Invalid evidence reference: {reason}. Cite exact lines and quotes from pinned source.")
        return output

    return agent


def _classify_error(exc: Exception, deps: ReviewDeps | None = None) -> TaskFailureReason:
    if isinstance(exc, UsageLimitExceeded):
        return "budget_exhausted"
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "deadline"
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    if "429" in msg or "rate limit" in msg or "ratelimit" in name:
        return "rate_limit"
    if isinstance(exc, UnexpectedModelBehavior):
        if "evidence" in msg or "quote" in msg or "line range" in msg or "digest" in msg:
            return "invalid_evidence"
        if deps is not None and any(e.get("stage") == "evidence_rejected" for e in deps.trace_events):
            return "invalid_evidence"
        return "schema_failure"
    return "provider_error"


def _build_prompt(task: ReviewTask) -> str:
    return (
        f"Task: {task.task_id} (role={task.role})\n"
        f"Repository: {task.repository_id} @ {task.commit_sha}\n"
        f"File: {task.path}\n"
        f"Changed symbols: {', '.join(task.changed_symbols) or 'none'}\n"
        f"Hunks: {', '.join(task.hunk_ids) or 'none'}\n"
        f"{task.context_notes}\n\n"
        f"Unified diff:\n```diff\n{task.patch}\n```\n\n"
        f"Pinned source excerpt:\n```text\n{task.source_excerpt}\n```"
    )


async def investigate(
    task: ReviewTask,
    deps: ReviewDeps,
    *,
    model: Any,
    provider_name: str = "groq",
    fallback_models: list[tuple[str, Any]] | None = None,
) -> TaskResult:
    if not task.patch and not task.source_excerpt:
        return TaskResult(
            task_id=task.task_id,
            status="failed",
            limitations=["Source or diff unavailable for task."],
            reason="unavailable_source",
        )

    routes: list[tuple[str, Any]] = []
    if provider_name in deps.allowed_providers:
        routes.append((provider_name, model))
    for fb_provider, fb_model in fallback_models or []:
        if fb_provider in deps.allowed_providers:
            routes.append((fb_provider, fb_model))

    if not routes:
        return TaskResult(
            task_id=task.task_id,
            status="failed",
            limitations=["No allowed provider configured for this tenant."],
            reason="provider_error",
        )

    last_reason: TaskFailureReason = "provider_error"
    total_input = 0
    total_output = 0
    total_requests = 0

    for idx, (route_provider, route_model) in enumerate(routes):
        agent = build_functional_agent(route_model, deps)
        try:
            run_result = await asyncio.wait_for(
                agent.run(
                    _build_prompt(task),
                    deps=deps,
                    usage_limits=UsageLimits(request_limit=task.budget_requests),
                ),
                timeout=deps.deadline_seconds,
            )
            usage = run_result.usage
            req_count = int(getattr(usage, "requests", 0) or 0)
            in_tok = int(getattr(usage, "input_tokens", 0) or 0)
            out_tok = int(getattr(usage, "output_tokens", 0) or 0)
            total_requests += req_count
            total_input += in_tok
            total_output += out_tok
            await deps.budget.record_usage(input_tokens=in_tok, output_tokens=out_tok, cost_usd=None)

            output: AgentReviewOutput = run_result.output
            if output.refused:
                deps.record_trace("task_refused", task_id=task.task_id, provider=route_provider)
                return TaskResult(
                    task_id=task.task_id,
                    status="failed",
                    limitations=output.limitations or ["Model refused to complete review."],
                    reason="model_refusal",
                    usage=UsageRecord(requests=total_requests, input_tokens=total_input, output_tokens=total_output, estimated_cost_usd=None),
                )
            deps.record_trace("task_completed", task_id=task.task_id, provider=route_provider, candidates=len(output.candidates))
            return TaskResult(
                task_id=task.task_id,
                status="completed",
                covered_hunk_ids=list(task.hunk_ids),
                candidates=output.candidates,
                limitations=output.limitations,
                usage=UsageRecord(requests=total_requests, input_tokens=total_input, output_tokens=total_output, estimated_cost_usd=None),
            )
        except Exception as exc:
            last_reason = _classify_error(exc, deps)
            deps.record_trace(
                "task_route_failed",
                task_id=task.task_id,
                provider=route_provider,
                reason=last_reason,
                has_fallback=idx < len(routes) - 1,
            )
            # Do not fall back on deterministic validation/budget exhaustion errors.
            if last_reason in {"budget_exhausted", "invalid_evidence", "schema_failure"}:
                break

    return TaskResult(
        task_id=task.task_id,
        status="failed",
        limitations=[f"Task failed: {last_reason}"],
        reason=last_reason,
        usage=UsageRecord(requests=total_requests, input_tokens=total_input, output_tokens=total_output, estimated_cost_usd=None),
    )
