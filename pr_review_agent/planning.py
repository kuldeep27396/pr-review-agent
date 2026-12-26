from __future__ import annotations

import hashlib
from typing import Annotated, Any, Callable, Awaitable

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from pydantic import BaseModel, ConfigDict, Field

from pr_review_agent.diff import ReviewManifest
from pr_review_agent.harness import ReviewTask, SharedRunBudget, TaskResult, UsageRecord
from pr_review_agent.impact import Impact


class RunBudgetConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tier: str
    max_model_attempts: int
    max_tool_attempts: int
    max_concurrency: int
    wall_clock_seconds: int
    reserved_for_verification: int = 2


def select_pilot_budget(eligible_file_count: int) -> RunBudgetConfig:
    if eligible_file_count <= 3:
        return RunBudgetConfig(
            tier="small",
            max_model_attempts=8,
            max_tool_attempts=20,
            max_concurrency=2,
            wall_clock_seconds=60,
            reserved_for_verification=2,
        )
    if eligible_file_count <= 10:
        return RunBudgetConfig(
            tier="medium",
            max_model_attempts=25,
            max_tool_attempts=80,
            max_concurrency=4,
            wall_clock_seconds=180,
            reserved_for_verification=5,
        )
    return RunBudgetConfig(
        tier="large",
        max_model_attempts=60,
        max_tool_attempts=200,
        max_concurrency=6,
        wall_clock_seconds=480,
        reserved_for_verification=10,
    )


def _task_id(run_id: str, role: str, path: str, hunk_ids: list[str]) -> str:
    raw = f"{role}:{path}:{','.join(sorted(hunk_ids))}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"{role}:{path}:{digest}"


def plan(
    manifest: ReviewManifest,
    impact: Impact,
    budget: RunBudgetConfig | SharedRunBudget,
    *,
    run_id: str = "run",
) -> list[ReviewTask]:
    """Deterministically plan mandatory functional and impact-gated specialist tasks."""
    max_models = budget.max_model_attempts
    reserved = getattr(budget, "reserved_for_verification", 0)
    available_for_dispatch = max(0, max_models - reserved)

    eligible = manifest.eligible_files()
    tasks: list[ReviewTask] = []
    symbol_names = [s.name for s in impact.changed_symbols + impact.removed_symbols]
    changed_by_path: dict[str, list[str]] = {}
    for sym in impact.changed_symbols + impact.removed_symbols:
        changed_by_path.setdefault(sym.path, []).append(sym.name)

    # 1. Every eligible code change always receives mandatory functional review.
    for mf in sorted(eligible, key=lambda f: f.path):
        hunk_ids = [h.hunk_id for h in mf.hunks]
        tasks.append(
            ReviewTask(
                task_id=_task_id(run_id, "functional", mf.path, hunk_ids),
                run_id=run_id,
                role="functional",
                path=mf.path,
                changed_symbols=sorted(set(changed_by_path.get(mf.path, []))),
                hunk_ids=hunk_ids,
                required=True,
                budget_requests=min(3, max(1, available_for_dispatch)),
                repository_id=str(manifest.snapshot.scope.repository_id),
                commit_sha=manifest.snapshot.head_sha,
                patch=mf.patch,
            )
        )

    estimated_cost = len(tasks)

    # 2. Cross-file specialist triggers only when interfaces, returns, or callers are affected.
    trigger_cross_file = (
        impact.has_interface_change
        or impact.has_return_change
        or bool(impact.affected_caller_paths)
        or bool(impact.removed_symbols)
    )
    if trigger_cross_file and eligible:
        primary = sorted(eligible, key=lambda f: f.path)[0]
        hunk_ids = [h.hunk_id for f in eligible for h in f.hunks]
        tasks.append(
            ReviewTask(
                task_id=_task_id(run_id, "cross_file", primary.path, sorted(set(impact.affected_caller_paths))),
                run_id=run_id,
                role="cross_file",
                path=primary.path,
                changed_symbols=sorted(set(symbol_names)),
                hunk_ids=hunk_ids,
                required=True,
                budget_requests=2,
                repository_id=str(manifest.snapshot.scope.repository_id),
                commit_sha=manifest.snapshot.head_sha,
                patch=primary.patch,
                context_notes=f"Affected callers: {', '.join(sorted(impact.affected_caller_paths)) or 'unknown'}",
            )
        )
        estimated_cost += 1

    # 3. Testing specialist triggers for changed behavior, interfaces, callers, or tests.
    has_test_file = any("test" in mf.path.lower() for mf in eligible)
    trigger_testing = bool(eligible) and (
        impact.has_behavior_change
        or impact.has_test_changes
        or has_test_file
        or impact.has_interface_change
        or impact.has_return_change
        or bool(impact.changed_symbols or impact.removed_symbols or impact.affected_caller_paths)
    )
    if trigger_testing and estimated_cost < available_for_dispatch:
        target = sorted(eligible, key=lambda f: f.path)[0]
        tasks.append(
            ReviewTask(
                task_id=_task_id(run_id, "testing", target.path, sorted(set(impact.related_test_paths))),
                run_id=run_id,
                role="testing",
                path=target.path,
                changed_symbols=sorted(set(symbol_names)),
                hunk_ids=[h.hunk_id for h in target.hunks],
                required=False,
                budget_requests=2,
                repository_id=str(manifest.snapshot.scope.repository_id),
                commit_sha=manifest.snapshot.head_sha,
                patch=target.patch,
                context_notes=f"Related tests: {', '.join(sorted(impact.related_test_paths)) or 'none found'}",
            )
        )

    tasks.sort(key=lambda t: (0 if t.required else 1, t.role, t.task_id))
    return tasks


def merge_task_results(existing: list[TaskResult], incoming: list[TaskResult]) -> list[TaskResult]:
    """Deduplicate by task_id deterministically while preserving total attempt usage."""
    by_id: dict[str, TaskResult] = {}
    for item in existing + incoming:
        if item.task_id not in by_id:
            by_id[item.task_id] = item
        else:
            prev = by_id[item.task_id]
            # Preserve all attempt usage records when duplicate task results arrive.
            cost = None
            if prev.usage.estimated_cost_usd is not None and item.usage.estimated_cost_usd is not None:
                cost = prev.usage.estimated_cost_usd + item.usage.estimated_cost_usd
            merged_usage = UsageRecord(
                requests=prev.usage.requests + item.usage.requests,
                input_tokens=prev.usage.input_tokens + item.usage.input_tokens,
                output_tokens=prev.usage.output_tokens + item.usage.output_tokens,
                tool_calls=prev.usage.tool_calls + item.usage.tool_calls,
                estimated_cost_usd=cost,
            )
            by_id[item.task_id] = prev.model_copy(update={"usage": merged_usage})
    return [by_id[k] for k in sorted(by_id)]


def evaluate_task_completeness(
    planned_tasks: list[ReviewTask],
    results: list[TaskResult],
) -> tuple[bool, list[str], list[str]]:
    """Check whether all mandatory tasks succeeded; report missing/failed required and skipped optional."""
    result_map = {r.task_id: r for r in results}
    missing_or_failed_required: list[str] = []
    skipped_optional: list[str] = []
    for task in planned_tasks:
        res = result_map.get(task.task_id)
        if task.required:
            if res is None or res.status != "completed":
                missing_or_failed_required.append(task.task_id)
        else:
            if res is None or res.status != "completed":
                skipped_optional.append(task.task_id)
    return len(missing_or_failed_required) == 0, missing_or_failed_required, skipped_optional


class SpecialistDispatchState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tasks: list[ReviewTask] = Field(default_factory=list)
    results: Annotated[list[TaskResult], merge_task_results] = Field(default_factory=list)


class SpecialistWorkerInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: ReviewTask


def build_specialist_graph(runner: Callable[[ReviewTask], Awaitable[TaskResult]]):
    """LangGraph Send-based fan-out/fan-in graph for isolated specialist execution."""

    def dispatch(state: SpecialistDispatchState) -> list[Send]:
        return [Send("run_specialist", {"task": task}) for task in state.tasks]

    async def run_specialist(state: dict[str, Any]) -> dict[str, Any]:
        task = state["task"]
        if isinstance(task, dict):
            task = ReviewTask.model_validate(task)
        try:
            res = await runner(task)
        except Exception as exc:
            res = TaskResult(
                task_id=task.task_id,
                status="failed",
                limitations=[f"specialist crashed: {type(exc).__name__}"],
                reason="provider_error",
            )
        return {"results": [res]}

    def finalize(state: SpecialistDispatchState) -> dict[str, Any]:
        return {}

    builder = StateGraph(SpecialistDispatchState)
    builder.add_node("run_specialist", run_specialist)
    builder.add_node("finalize", finalize)
    builder.add_conditional_edges(START, dispatch, ["run_specialist"])
    builder.add_edge("run_specialist", "finalize")
    builder.add_edge("finalize", END)
    # Ephemeral fan-out subgraph: never persist ReviewTask source excerpts/patches into parent checkpoints.
    return builder.compile(checkpointer=False)
