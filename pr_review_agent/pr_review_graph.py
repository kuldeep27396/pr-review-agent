from __future__ import annotations

from typing import Any, Literal

from langgraph.graph import END, START, StateGraph
from pydantic import Field

from pr_review_agent.config import Settings
from pr_review_agent.diff import ReviewManifest
from pr_review_agent.findings import (
    FindingCandidate,
    FindingStore,
    InMemoryFindingStore,
    TaskOutcome,
    make_fingerprint,
    reconcile,
)

_MAX_PRIOR_CHECKS_PER_RUN = 5


def _prior_check_order(finding_ids: list[str], seed: str) -> list[str]:
    if len(finding_ids) <= 1:
        return finding_ids
    offset = sum(seed.encode()) % len(finding_ids)
    return finding_ids[offset:] + finding_ids[:offset]
from pr_review_agent.github import GitHubClient
from pr_review_agent.llm import LLMClient
from pr_review_agent.models import (
    AppBaseModel,
    ChangedFile,
    FileReview,
    PullRequestContext,
    PullRequestWebhookPayload,
    ReviewIssue,
    ReviewOutput,
    Scope,
    Snapshot,
)
from pr_review_agent.policy import CoverageStatus, Decision, GitHubReviewEvent, Recommendation, resolve_policy
from pr_review_agent.publication import (
    InMemoryPublicationStore,
    InMemoryTaskResultStore,
    PublicationReceipt,
    PublicationStore,
    Publisher,
    StoredTaskResult,
    TaskResultStore,
)
from pr_review_agent.review import ReviewService


class PRReviewGraphState(AppBaseModel):
    """Checkpoint-safe workflow state: IDs, immutable revisions, task IDs, and decision metadata only."""

    run_id: str = ""
    delivery_id: str = ""
    owner: str = ""
    repo: str = ""
    repository_id: str = ""
    pr_number: int = 0
    installation_id: int = 0
    base_sha: str = ""
    merge_base_sha: str = ""
    head_sha: str = ""
    force_full_review: bool = False
    policy_version: str = ""
    manifest_ref: str = ""
    task_ids: list[str] = Field(default_factory=list)
    completed_task_ids: list[str] = Field(default_factory=list)
    failed_task_ids: list[str] = Field(default_factory=list)
    include_paths: list[str] | None = None
    coverage: CoverageStatus = "none"
    recommendation: Recommendation = "incomplete"
    github_event: GitHubReviewEvent | None = None
    decision_reasons: list[str] = Field(default_factory=list)
    publication_intent_id: str = ""
    skip_processing: bool = False
    skip_reason: str = ""


class GraphRuntime:
    """In-process ephemeral store for credentials, source contents, and services outside graph checkpoints."""

    def __init__(self) -> None:
        self.tokens: dict[str, str] = {}
        self.pr_contexts: dict[str, PullRequestContext] = {}
        self.effective_settings: dict[str, Settings] = {}
        self.manifests: dict[str, ReviewManifest] = {}
        self.files: dict[str, list[ChangedFile]] = {}
        self.reviews: dict[str, ReviewOutput] = {}
        self.receipts: dict[str, PublicationReceipt] = {}
        self.leases: dict[str, Any] = {}

    def clear_run(self, run_id: str) -> None:
        for bucket in (
            self.tokens,
            self.pr_contexts,
            self.effective_settings,
            self.manifests,
            self.files,
            self.reviews,
            self.receipts,
            self.leases,
        ):
            bucket.pop(run_id, None)


def initial_state_from_payload(
    payload: PullRequestWebhookPayload,
    delivery_id: str,
    *,
    run_id: str | None = None,
    force_full_review: bool = False,
) -> PRReviewGraphState:
    owner = payload.repository.owner.login
    repo = payload.repository.name
    effective_run_id = run_id or delivery_id
    return PRReviewGraphState(
        run_id=effective_run_id,
        delivery_id=delivery_id,
        owner=owner,
        repo=repo,
        repository_id=f"{owner}/{repo}",
        pr_number=payload.pull_request.number,
        installation_id=payload.installation.id,
        base_sha=payload.pull_request.base.sha if payload.pull_request.base else "",
        head_sha=payload.pull_request.head.sha,
        force_full_review=force_full_review,
    )


def route_after_fetch_pr_context(state: PRReviewGraphState) -> Literal["resolve_effective_settings", END]:
    if state.skip_processing:
        return END
    return "resolve_effective_settings"


def route_after_rule_evaluation(state: PRReviewGraphState) -> Literal["determine_incremental_scope", END]:
    if state.skip_processing:
        return END
    return "determine_incremental_scope"


def route_after_incremental_scope(state: PRReviewGraphState) -> Literal["fetch_reviewable_files", END]:
    if state.skip_processing:
        return END
    return "fetch_reviewable_files"


def route_after_file_fetch(state: PRReviewGraphState) -> Literal["generate_review", END]:
    if state.skip_processing:
        return END
    if not state.task_ids and not state.manifest_ref:
        return END
    return "generate_review"


def route_after_review_generation(state: PRReviewGraphState) -> Literal["post_review", END]:
    if state.skip_processing or state.github_event is None:
        return END
    return "post_review"


def build_pr_review_graph(
    base_settings: Settings,
    github_client: GitHubClient,
    llm_client: LLMClient,
    logger: Any,
    *,
    checkpointer: Any = None,
    task_store: TaskResultStore | None = None,
    publication_store: PublicationStore | None = None,
    publisher: Publisher | None = None,
    runtime: GraphRuntime | None = None,
    job_store: Any = None,
    finding_store: FindingStore | None = None,
    pydantic_ai_model: Any = None,
):
    rt = runtime or GraphRuntime()
    tasks = task_store or InMemoryTaskResultStore()
    pub_store = publication_store or InMemoryPublicationStore()
    findings_repo = finding_store or InMemoryFindingStore()
    pub = publisher or Publisher(github_client, pub_store, logger, job_store=job_store)

    def _run_key(state: PRReviewGraphState) -> str:
        return state.run_id or state.delivery_id or f"{state.owner}/{state.repo}#{state.pr_number}"

    async def initialize_context(state: PRReviewGraphState) -> dict[str, Any]:
        run_id = _run_key(state)
        return {
            "run_id": run_id,
            "repository_id": state.repository_id or f"{state.owner}/{state.repo}",
        }

    async def fetch_installation_token(state: PRReviewGraphState) -> dict[str, Any]:
        run_id = _run_key(state)
        token = await github_client.get_installation_token(state.installation_id)
        rt.tokens[run_id] = token
        return {}

    async def fetch_pull_request_context(state: PRReviewGraphState) -> dict[str, Any]:
        run_id = _run_key(state)
        token = rt.tokens[run_id]
        pr_context = await github_client.get_pull_request(
            state.owner,
            state.repo,
            state.pr_number,
            token,
        )
        fetched_base = pr_context.base_sha or state.base_sha
        fetched_merge_base = pr_context.merge_base_sha or fetched_base
        fetched_head = pr_context.head_sha or state.head_sha
        if (
            (state.base_sha and pr_context.base_sha and pr_context.base_sha != state.base_sha)
            or (state.merge_base_sha and pr_context.merge_base_sha and pr_context.merge_base_sha != state.merge_base_sha)
            or (state.head_sha and pr_context.head_sha and pr_context.head_sha != state.head_sha)
        ):
            logger.info(
                "Snapshot changed before review start owner=%s repo=%s pr=%s run_id=%s",
                state.owner,
                state.repo,
                state.pr_number,
                run_id,
            )
            return {"skip_processing": True, "skip_reason": "snapshot_changed"}
        fetched_snapshot = Snapshot(
            scope=Scope(
                installation_id=state.installation_id,
                repository_id=state.repository_id or f"{state.owner}/{state.repo}",
                pr_number=state.pr_number,
            ),
            base_sha=fetched_base,
            merge_base_sha=fetched_merge_base,
            head_sha=fetched_head,
        )
        lease = rt.leases.get(run_id)
        if lease is not None and job_store is not None and hasattr(job_store, "pin_snapshot"):
            if not await job_store.pin_snapshot(lease, fetched_snapshot):
                logger.info(
                    "Snapshot pin rejected owner=%s repo=%s pr=%s run_id=%s",
                    state.owner,
                    state.repo,
                    state.pr_number,
                    run_id,
                )
                return {"skip_processing": True, "skip_reason": "snapshot_changed"}
        rt.pr_contexts[run_id] = pr_context
        return {
            "base_sha": fetched_base,
            "merge_base_sha": fetched_merge_base,
            "head_sha": fetched_head,
        }

    async def resolve_effective_settings(state: PRReviewGraphState) -> dict[str, Any]:
        run_id = _run_key(state)
        token = rt.tokens[run_id]
        pr_context = rt.pr_contexts[run_id]
        # Load repository rules exclusively from the trusted base revision, never head_sha.
        trusted_base_sha = pr_context.merge_base_sha or pr_context.base_sha
        repo_config_text = None
        if trusted_base_sha:
            repo_config_text = await github_client.get_repo_config_text(
                state.owner,
                state.repo,
                trusted_base_sha,
                token,
            )
        command_options = {"enable_incremental_reviews": False} if state.force_full_review else None
        policy = resolve_policy(
            Scope(
                installation_id=state.installation_id,
                repository_id=state.repository_id or f"{state.owner}/{state.repo}",
                pr_number=state.pr_number,
            ),
            base_sha=trusted_base_sha,
            service_settings=base_settings,
            repo_config_text=repo_config_text,
            command_options=command_options,
        )
        if "repo_base_invalid" in policy.source_layers:
            logger.warning(
                "Ignored invalid repo config owner=%s repo=%s base=%s",
                state.owner,
                state.repo,
                trusted_base_sha,
            )
        rt.effective_settings[run_id] = policy.settings
        return {"policy_version": policy.policy_version}

    async def apply_pr_rules(state: PRReviewGraphState) -> dict[str, Any]:
        run_id = _run_key(state)
        pr_context = rt.pr_contexts[run_id]
        effective_settings = rt.effective_settings[run_id]
        pr_text = f"{pr_context.title}\n{pr_context.body}"

        if effective_settings.should_ignore_pr(pr_text):
            logger.info(
                "Ignoring PR by keyword owner=%s repo=%s pr=%s",
                state.owner,
                state.repo,
                state.pr_number,
            )
            return {"skip_processing": True, "skip_reason": "ignored by keyword"}

        if effective_settings.is_summary_only(pr_text):
            rt.effective_settings[run_id] = effective_settings.with_overrides({"max_comments_per_review": 0})
        return {}

    async def determine_incremental_scope(state: PRReviewGraphState) -> dict[str, Any]:
        run_id = _run_key(state)
        effective_settings = rt.effective_settings[run_id]
        if not effective_settings.enable_incremental_reviews:
            return {}

        token = rt.tokens[run_id]
        pr_context = rt.pr_contexts[run_id]
        latest_commit = await github_client.get_latest_agent_review_commit(
            state.owner,
            state.repo,
            state.pr_number,
            token,
        )
        if latest_commit == pr_context.head_sha:
            logger.info(
                "Skipping duplicate reviewed commit owner=%s repo=%s pr=%s",
                state.owner,
                state.repo,
                state.pr_number,
            )
            return {"skip_processing": True, "skip_reason": "already reviewed commit"}

        if not latest_commit:
            return {}

        try:
            include_paths = await github_client.compare_filenames(
                state.owner,
                state.repo,
                latest_commit,
                pr_context.head_sha,
                token,
            )
            # GitHub compare API caps files at 300; fall back to full manifest on uncertain/truncated compare.
            if len(include_paths) >= 300 or not include_paths:
                logger.warning(
                    "Incremental compare uncertain or truncated; falling back to full manifest owner=%s repo=%s pr=%s count=%s",
                    state.owner,
                    state.repo,
                    state.pr_number,
                    len(include_paths),
                )
                return {"include_paths": None}
            return {"include_paths": sorted(include_paths)}
        except Exception:
            logger.exception(
                "Incremental compare failed; falling back to full PR review owner=%s repo=%s pr=%s",
                state.owner,
                state.repo,
                state.pr_number,
            )
            return {"include_paths": None}

    async def fetch_reviewable_files(state: PRReviewGraphState) -> dict[str, Any]:
        run_id = _run_key(state)
        token = rt.tokens[run_id]
        pr_context = rt.pr_contexts[run_id]
        effective_settings = rt.effective_settings[run_id]
        include_set = set(state.include_paths) if state.include_paths is not None else None
        manifest, files = await github_client.get_review_manifest(
            state.owner,
            state.repo,
            pr_context,
            token,
            review_settings=effective_settings,
            include_paths=include_set,
            installation_id=state.installation_id,
            repository_id=state.repository_id or f"{state.owner}/{state.repo}",
        )
        rt.manifests[run_id] = manifest
        rt.files[run_id] = files
        has_gaps = (
            bool(manifest.deferred_paths())
            or bool(manifest.missing_patch_paths())
            or not manifest.snapshot_consistent
            or manifest.api_truncated
        )
        if not files and not has_gaps:
            logger.info("No reviewable files found for %s/%s#%s", state.owner, state.repo, state.pr_number)
            return {"manifest_ref": "", "task_ids": [], "skip_processing": True, "skip_reason": "no reviewable files"}
        task_ids = [f"file:{f.path}" for f in files]
        manifest_ref = f"manifest:{run_id}:{pr_context.head_sha}"
        return {"manifest_ref": manifest_ref, "task_ids": task_ids}

    def _resolve_pydantic_ai_model(effective_settings: Settings) -> Any:
        if pydantic_ai_model is not None:
            return pydantic_ai_model
        return f"{effective_settings.llm_provider}:{effective_settings.review_model}"

    async def _run_pydantic_ai_engine(
        *,
        run_id: str,
        scope: Scope,
        snapshot: Snapshot,
        effective_settings: Settings,
        files: list[ChangedFile],
        manifest: ReviewManifest | None,
        identity: dict[str, Any],
        prior_results: dict[str, StoredTaskResult],
    ) -> tuple[ReviewOutput, list[TaskOutcome], list[str], list[str], Any, Any, list[str]]:
        from pr_review_agent.agents.cross_file import investigate_cross_file
        from pr_review_agent.agents.functional import investigate
        from pr_review_agent.agents.testing import investigate_tests
        from pr_review_agent.agents.verifier import verify
        from pr_review_agent.harness import ReviewDeps, SharedRunBudget, TaskResult
        from pr_review_agent.impact import Impact, detect_behavior_change, detect_changed_symbols, plan_context
        from pr_review_agent.planning import (
            build_specialist_graph,
            evaluate_task_completeness,
            merge_task_results,
            plan as plan_tasks,
            select_pilot_budget,
        )
        from pr_review_agent.policy import ReviewFacts, decide
        from pr_review_agent.source import ScopedSourceReader
        from pr_review_agent.verification import VerifiedFinding, rank, render_concise_review

        head_map = {f.path: f.content for f in files if f.content}
        base_map = {f.path: f.base_content for f in files if f.base_content}
        rev_maps: dict[str, dict[str, str]] = {}
        if snapshot.head_sha:
            rev_maps[snapshot.head_sha] = head_map
        base_rev = snapshot.merge_base_sha or snapshot.base_sha
        if base_rev:
            rev_maps[base_rev] = base_map

        reader = ScopedSourceReader(snapshot, rev_maps, exclude_patterns=effective_settings.exclude_patterns)
        all_changed = []
        all_removed = []
        has_iface = False
        any_behavior = False
        for f in files:
            changed, removed, iface = detect_changed_symbols(f.path, f.base_content or None, f.content or None)
            all_changed.extend(changed)
            all_removed.extend(removed)
            has_iface = has_iface or iface
            any_behavior = any_behavior or detect_behavior_change(
                f.path,
                f.base_content if f.status != "added" and f.base_content != "" else ("" if f.status == "added" else None),
                f.content if f.status != "removed" and f.content != "" else ("" if f.status == "removed" else None),
                f.patch,
            )

        ctx_bundle = plan_context(snapshot, all_changed + all_removed, reader=reader)
        impact = Impact(
            changed_symbols=all_changed,
            removed_symbols=all_removed,
            affected_caller_paths=sorted({r.path for r in ctx_bundle.evidence_refs if r.path not in head_map}),
            related_test_paths=sorted({s.evidence_ref.path for s in ctx_bundle.slices if s.relationship == "related_test"}),
            has_interface_change=has_iface,
            has_return_change=has_iface,
            has_test_changes=ctx_bundle.has_test_changes,
            has_behavior_change=any_behavior,
        )
        budget_cfg = select_pilot_budget(len(files))
        shared_budget = SharedRunBudget(
            max_model_attempts=budget_cfg.max_model_attempts,
            max_tool_attempts=budget_cfg.max_tool_attempts,
            reserved_for_verification=budget_cfg.reserved_for_verification,
        )
        pinned_sources: dict[tuple[str, str], str] = {}
        for f in files:
            if snapshot.head_sha and f.content:
                pinned_sources[(snapshot.head_sha, f.path)] = f.content
            if base_rev and f.base_content:
                pinned_sources[(base_rev, f.path)] = f.base_content

        allowed_providers = (
            (effective_settings.llm_provider,) + tuple(effective_settings.allowed_fallback_providers)
        )
        deps = ReviewDeps(
            scope=scope,
            snapshot=snapshot,
            budget=shared_budget,
            allowed_providers=allowed_providers,
            pinned_sources=pinned_sources,
        )
        model = _resolve_pydantic_ai_model(effective_settings)
        effective_manifest = manifest
        if effective_manifest is None:
            from pr_review_agent.diff import build_manifest
            from pr_review_agent.models import GitHubChangedFile

            effective_manifest = build_manifest(
                snapshot,
                [
                    GitHubChangedFile(
                        filename=f.path,
                        status=f.status,
                        additions=f.additions,
                        deletions=f.deletions,
                        changes=f.additions + f.deletions,
                        patch=f.patch,
                    )
                    for f in files
                ],
                effective_settings,
            )

        planned_tasks = plan_tasks(effective_manifest, impact, budget_cfg, run_id=run_id)
        file_lookup = {f.path: f for f in files}
        for task in planned_tasks:
            cf = file_lookup.get(task.path)
            if cf is not None:
                task.source_excerpt = cf.content[: effective_settings.max_file_context_chars]
                task.base_excerpt = cf.base_content[: effective_settings.max_file_context_chars]

        async def _lease_still_active() -> bool:
            lease = rt.leases.get(run_id)
            if lease is not None and job_store is not None:
                return bool(await job_store.heartbeat(lease))
            return True

        restored_task_results: list[TaskResult] = []
        tasks_to_run = []
        for task in planned_tasks:
            prior = prior_results.get(task.task_id)
            if (
                prior is not None
                and prior.status == "completed"
                and prior.result_summary.get("identity") == identity
                and "result" in prior.result_summary
            ):
                restored_tr = TaskResult.model_validate(prior.result_summary["result"])
                restored_task_results.append(restored_tr)
                shared_budget.reserved_requests += restored_tr.usage.requests
                shared_budget.reserved_tool_calls += restored_tr.usage.tool_calls
                await shared_budget.record_usage(
                    input_tokens=restored_tr.usage.input_tokens,
                    output_tokens=restored_tr.usage.output_tokens,
                    cost_usd=restored_tr.usage.estimated_cost_usd,
                )
            else:
                tasks_to_run.append(task)

        async def _run_task(task):
            if task.role == "cross_file":
                res = await investigate_cross_file(task, deps, model=model)
            elif task.role == "testing":
                res = await investigate_tests(task, deps, model=model)
            else:
                res = await investigate(task, deps, model=model, provider_name=effective_settings.llm_provider)
            if res.status == "completed" and await _lease_still_active():
                await tasks.put(
                    StoredTaskResult(
                        run_id=run_id,
                        task_id=res.task_id,
                        status="completed",
                        result_summary={"identity": identity, "result": res.model_dump(mode="json")},
                    )
                )
            return res

        new_results: list[TaskResult] = []
        if tasks_to_run:
            spec_graph = build_specialist_graph(_run_task)
            out = await spec_graph.ainvoke({"tasks": tasks_to_run, "results": []})
            new_results = out["results"]
        task_results = merge_task_results(restored_task_results, new_results)
        all_required_ok, missing_req, skipped_optional = evaluate_task_completeness(planned_tasks, task_results)
        task_by_id = {t.task_id: t for t in planned_tasks}

        verified_findings = []
        verifier_failed = False
        for tr in task_results:
            if tr.status != "completed":
                continue
            for cand in tr.candidates:
                cand_fp = make_fingerprint(
                    cand.category,
                    cand.affected_symbol,
                    cand.actual or cand.impact or cand.primary_location,
                    [r.path for r in cand.evidence_refs],
                )
                verify_key = f"verify:{tr.task_id}:{cand_fp}"
                prior_v = prior_results.get(verify_key)
                restored_vf: VerifiedFinding | None = None
                if (
                    prior_v is not None
                    and prior_v.status == "completed"
                    and prior_v.result_summary.get("identity") == identity
                    and "verified" in prior_v.result_summary
                ):
                    candidate_vf = VerifiedFinding.model_validate(prior_v.result_summary["verified"])
                    if not candidate_vf.verifier_failed:
                        restored_vf = candidate_vf
                if restored_vf is not None:
                    vf = restored_vf
                else:
                    vf = await verify(cand, ctx_bundle, deps=deps, model=model)
                    if not vf.verifier_failed and await _lease_still_active():
                        await tasks.put(
                            StoredTaskResult(
                                run_id=run_id,
                                task_id=verify_key,
                                status="completed",
                                result_summary={"identity": identity, "verified": vf.model_dump(mode="json")},
                            )
                        )
                verified_findings.append(vf)
                if vf.verifier_failed:
                    verifier_failed = True

        patches_by_path = {f.path: f.patch for f in files}
        pub_plan = rank(verified_findings, effective_settings.max_comments_per_review, patches_by_path=patches_by_path)

        analyses: list[FileReview] = []
        completed_ids: list[str] = []
        failed_ids: list[str] = []
        outcomes: list[TaskOutcome] = []
        result_by_path: dict[str, list[Any]] = {}
        for tr in task_results:
            planned = task_by_id.get(tr.task_id)
            path = planned.path if planned is not None else tr.task_id
            result_by_path.setdefault(path, []).append(tr)

        for f in files:
            path_results = result_by_path.get(f.path, [])
            req_results = [r for r in path_results if task_by_id.get(r.task_id) and task_by_id[r.task_id].required]
            errored = (not req_results) or any(r.status != "completed" for r in req_results)
            if manifest is not None:
                manifest.mark_file_hunks(f.path, "failed" if errored else "reviewed")
            path_vfs = [vf for vf in pub_plan.summary_actionable if vf.path == f.path]
            issues = [
                ReviewIssue(
                    line=vf.line,
                    type=vf.candidate.category if vf.candidate.category in {"bug", "security", "performance", "maintainability", "best-practice"} else "bug",
                    severity=vf.candidate.severity,
                    message=vf.candidate.actual or vf.candidate.impact or vf.reason,
                    suggestion=vf.candidate.suggested_fix,
                )
                for vf in path_vfs
            ]
            fr = FileReview(
                path=f.path,
                assessment="COMMENT" if (errored or issues) else "APPROVE",
                summary=f"Analyzed by pydantic_ai engine ({len(issues)} verified issue(s))." if not errored else "Task failed under pydantic_ai engine.",
                issues=issues,
                patch=f.patch,
                errored=errored,
                error_reason="agent_task_failed" if errored else "",
            )
            analyses.append(fr)
            tid = f"file:{f.path}"
            if errored:
                failed_ids.append(tid)
            else:
                completed_ids.append(tid)
            outcomes.append(
                TaskOutcome(
                    task_id=tid,
                    path=f.path,
                    status="failed" if errored else "completed",
                    candidates=[
                        FindingCandidate(
                            category=vf.candidate.category,
                            severity=vf.candidate.severity,
                            canonical_symbol=vf.candidate.affected_symbol,
                            root_cause=vf.candidate.actual or vf.candidate.impact or vf.reason,
                            primary_path=vf.path,
                            display_line=vf.line,
                            evidence_anchors=[r.path for r in vf.candidate.evidence_refs],
                            verified=(vf.status == "confirmed"),
                            message=vf.candidate.actual or vf.candidate.impact or vf.reason,
                        )
                        for vf in path_vfs
                    ],
                )
            )

        open_high_or_critical_unverified = any(
            vf.status == "insufficient"
            and vf.candidate.severity in {"high", "critical"}
            and vf.candidate.attribution != "pre_existing"
            for vf in pub_plan.uncertain_or_preexisting
        )
        engine_facts = ReviewFacts(
            eligible_count=len(files) + len(effective_manifest.deferred_paths()),
            completed_count=len(completed_ids),
            failed_count=len(set(missing_req)) + (1 if verifier_failed else 0),
            coverage_override=effective_manifest.coverage_status(),
            has_verified_blocking_finding=bool(pub_plan.summary_blockers),
            has_open_finding=bool(pub_plan.summary_actionable),
            open_high_or_critical_unverified=open_high_or_critical_unverified,
            publication_mode=effective_settings.publication_mode,
            post_review_summary=effective_settings.post_review_summary,
            allow_blocking=effective_settings.publication_mode in {"blocking", "approval"},
            allow_auto_approve=effective_settings.publication_mode == "approval",
        )
        decision = decide(engine_facts)
        limitations = []
        if missing_req:
            limitations.append(f"Missing required tasks: {', '.join(missing_req)}")
        if skipped_optional:
            limitations.append(f"Optional task(s) skipped: {', '.join(skipped_optional)}")
        if verifier_failed:
            limitations.append("One or more verification checks failed.")
        body = render_concise_review(
            recommendation=decision.recommendation,
            coverage=decision.coverage,
            plan=pub_plan,
            limitations=limitations,
        )
        review = ReviewOutput(
            event=decision.github_event,
            body=body,
            comments=pub_plan.inline_comments,
            analyses=analyses,
            coverage=decision.coverage,
            recommendation=decision.recommendation,
            reasons=decision.reasons,
            deferred_paths=effective_manifest.deferred_paths(),
            missing_patch_paths=effective_manifest.missing_patch_paths(),
        )
        return review, outcomes, completed_ids, failed_ids, engine_facts, pub_plan, limitations

    async def generate_review(state: PRReviewGraphState) -> dict[str, Any]:
        run_id = _run_key(state)
        effective_settings = rt.effective_settings[run_id]
        pr_context = rt.pr_contexts[run_id]
        manifest = rt.manifests.get(run_id)
        files = rt.files.get(run_id, [])
        scope = Scope(
            installation_id=state.installation_id,
            repository_id=state.repository_id or f"{state.owner}/{state.repo}",
            pr_number=state.pr_number,
        )
        snapshot = Snapshot(
            scope=scope,
            base_sha=pr_context.base_sha or state.base_sha,
            merge_base_sha=pr_context.merge_base_sha or pr_context.base_sha or state.base_sha,
            head_sha=pr_context.head_sha or state.head_sha,
        )

        # Resume awareness: load already completed task results for this run_id.
        identity = {
            "snapshot": snapshot.model_dump(mode="json"),
            "policy": state.policy_version,
            "engine": effective_settings.review_engine,
            "model": effective_settings.review_model,
        }
        prior_results = await tasks.get_all(run_id)
        for prior in prior_results.values():
            prior_id = prior.result_summary.get("identity")
            if (
                isinstance(prior_id, dict)
                and "snapshot" in prior_id
                and prior_id["snapshot"] != identity["snapshot"]
            ):
                logger.info(
                    "Stored task snapshot differs from current snapshot; superseding run_id=%s",
                    run_id,
                )
                return {"skip_processing": True, "skip_reason": "snapshot_changed"}

        review_service = ReviewService(effective_settings, llm_client, logger)

        restored_analyses: list[FileReview] = []
        pending_files: list[ChangedFile] = []
        for f in files:
            tid = f"file:{f.path}"
            prior = prior_results.get(tid)
            reusable = (
                prior is not None
                and prior.status == "completed"
                and prior.result_summary.get("identity") == identity
            )
            if reusable:
                summary_data = prior.result_summary
                raw_issues = summary_data.get("issues", [])
                restored_issues = [ReviewIssue.model_validate(item) for item in raw_issues] if isinstance(raw_issues, list) else []
                restored_analyses.append(
                    FileReview(
                        path=f.path,
                        assessment=str(summary_data.get("assessment") or "APPROVE"),
                        summary=str(summary_data.get("summary") or "Restored from completed task checkpoint."),
                        issues=restored_issues,
                        patch=f.patch,
                    )
                )
                if manifest is not None:
                    manifest.mark_file_hunks(f.path, "reviewed")
            else:
                pending_files.append(f)

        completed_ids: list[str] = []
        failed_ids: list[str] = []
        task_outcomes: list[TaskOutcome] = []
        engine_facts: Any = None
        engine_plan: Any = None
        engine_limitations: list[str] = []

        if effective_settings.review_engine == "pydantic_ai":
            (
                review,
                task_outcomes,
                completed_ids,
                failed_ids,
                engine_facts,
                engine_plan,
                engine_limitations,
            ) = await _run_pydantic_ai_engine(
                run_id=run_id,
                scope=scope,
                snapshot=snapshot,
                effective_settings=effective_settings,
                files=files,
                manifest=manifest,
                identity=identity,
                prior_results=prior_results,
            )
        else:
            if pending_files or not restored_analyses:
                review = await review_service.review_pull_request(
                    pending_files,
                    pr_context,
                    manifest=manifest,
                )
            else:
                review = None

            if review is None and not restored_analyses:
                logger.info("No review generated for %s/%s#%s", state.owner, state.repo, state.pr_number)
                return {"skip_processing": True, "skip_reason": "no review generated"}

            all_analyses = restored_analyses + (review.analyses if review is not None else [])
            if restored_analyses:
                from pr_review_agent.policy import ReviewFacts, decide

                completed_a = [a for a in all_analyses if not a.skipped and not a.errored]
                failed_a = [a for a in all_analyses if a.errored]
                skipped_a = [a for a in all_analyses if a.skipped]
                all_issues = [i for a in completed_a for i in a.issues]
                dec = decide(
                    ReviewFacts(
                        eligible_count=len(all_analyses) + (len(manifest.deferred_paths()) if manifest else 0),
                        completed_count=len(completed_a),
                        failed_count=len(failed_a),
                        skipped_required_count=len(skipped_a),
                        coverage_override=manifest.coverage_status() if manifest else None,
                        has_open_finding=bool(all_issues),
                        open_high_or_critical_unverified=any(i.severity in {"high", "critical"} for i in all_issues),
                        publication_mode=effective_settings.publication_mode,
                        post_review_summary=effective_settings.post_review_summary,
                    )
                )
                comments, overflow = review_service._build_inline_comments(completed_a)
                body = review_service._compose_structured_summary(
                    decision=dec,
                    executive_summary=review_service._fallback_executive_summary(
                        decision=dec,
                        completed_analyses=completed_a,
                        failed_analyses=failed_a,
                        skipped_analyses=skipped_a,
                        overflow_issues=overflow,
                        comments=comments,
                        manifest=manifest,
                    ),
                    analyses=all_analyses,
                    overflow_issues=overflow,
                    comments=comments,
                    manifest=manifest,
                )
                review = ReviewOutput(
                    event=dec.github_event,
                    body=body,
                    comments=comments,
                    analyses=all_analyses,
                    coverage=dec.coverage,
                    recommendation=dec.recommendation,
                    reasons=dec.reasons,
                    deferred_paths=manifest.deferred_paths() if manifest else [],
                    missing_patch_paths=manifest.missing_patch_paths() if manifest else [],
                )
            elif review is None:
                return {"skip_processing": True, "skip_reason": "no review generated"}

            for analysis in review.analyses:
                tid = f"file:{analysis.path}"
                if analysis.errored:
                    failed_ids.append(tid)
                elif not analysis.skipped:
                    completed_ids.append(tid)

        if effective_settings.review_engine == "legacy":
            for analysis in review.analyses:
                tid = f"file:{analysis.path}"
                if analysis.errored:
                    status: Literal["completed", "failed", "skipped"] = "failed"
                elif analysis.skipped:
                    status = "skipped"
                else:
                    status = "completed"
                await tasks.put(
                    StoredTaskResult(
                        run_id=run_id,
                        task_id=tid,
                        status=status,
                        result_summary={
                            "identity": identity,
                            "assessment": analysis.assessment,
                            "summary": analysis.summary,
                            "issue_count": len(analysis.issues),
                            "issues": [issue.model_dump(by_alias=True) for issue in analysis.issues],
                            "patch": analysis.patch,
                            "error_reason": analysis.error_reason,
                        },
                    )
                )

            # Preserve prior completed legacy file tasks on resume (only matching identity).
            for tid, prior in prior_results.items():
                if (
                    tid.startswith("file:")
                    and prior.status == "completed"
                    and prior.result_summary.get("identity") == identity
                    and tid not in completed_ids
                ):
                    completed_ids.append(tid)

        # Reconcile cross-commit PR findings memory.
        prior_findings = await findings_repo.list_findings(scope)
        removed_paths = {f.path for f in files if f.status == "removed"}
        renamed_map = {f.previous_path: f.path for f in files if f.previous_path}
        if not task_outcomes:
            for analysis in review.analyses:
                t_status: Literal["completed", "failed", "skipped"] = (
                    "failed" if analysis.errored else ("skipped" if analysis.skipped else "completed")
                )
                candidates = [
                    FindingCandidate(
                        category=issue.issue_type,
                        severity=issue.severity,
                        canonical_symbol="",
                        root_cause=issue.message,
                        primary_path=analysis.path,
                        display_line=issue.line,
                        evidence_anchors=[analysis.path],
                        verified=False,
                        message=issue.message,
                    )
                    for issue in analysis.issues
                ]
                task_outcomes.append(
                    TaskOutcome(
                        task_id=f"file:{analysis.path}",
                        path=analysis.path,
                        status=t_status,
                        candidates=candidates,
                    )
                )
        reconciliation = reconcile(
            prior_findings,
            task_outcomes,
            snapshot,
            removed_paths=removed_paths,
            renamed_map=renamed_map,
        )

        # Actively verify omitted prior findings against current pinned head content on the active engine.
        if reconciliation.verification_requests and prior_findings:
            import json

            from pr_review_agent.agents.verifier import (
                PriorFindingCheckVerdict,
                prior_finding_window,
                validate_prior_finding_check,
                verify_prior_finding,
            )
            from pr_review_agent.harness import ReviewDeps, SharedRunBudget

            prior_by_id = {f.finding_id: f for f in prior_findings}
            completed_outcome_by_path = {
                o.path: o for o in task_outcomes if o.status == "completed"
            }
            content_by_path = {f.path: f.content for f in files if f.content}
            resolved_fps: set[str] = set()
            resolution_details: dict[str, dict[str, Any]] = {}
            reobserved_any = False

            pai_deps: ReviewDeps | None = None
            pai_model: Any = None
            if effective_settings.review_engine == "pydantic_ai":
                base_rev = snapshot.merge_base_sha or snapshot.base_sha
                pinned_sources: dict[tuple[str, str], str] = {}
                for cf in files:
                    if snapshot.head_sha and cf.content:
                        pinned_sources[(snapshot.head_sha, cf.path)] = cf.content
                    if base_rev and cf.base_content:
                        pinned_sources[(base_rev, cf.path)] = cf.base_content
                pai_deps = ReviewDeps(
                    scope=scope,
                    snapshot=snapshot,
                    budget=SharedRunBudget(max_model_attempts=2 * _MAX_PRIOR_CHECKS_PER_RUN, max_tool_attempts=2 * _MAX_PRIOR_CHECKS_PER_RUN, reserved_for_verification=4),
                    allowed_providers=(effective_settings.llm_provider,) + tuple(effective_settings.allowed_fallback_providers),
                    pinned_sources=pinned_sources,
                )
                pai_model = _resolve_pydantic_ai_model(effective_settings)

            prior_checks_done = 0
            for fid in _prior_check_order(list(dict.fromkeys(reconciliation.verification_requests)), snapshot.head_sha):
                if prior_checks_done >= _MAX_PRIOR_CHECKS_PER_RUN:
                    break
                pf = prior_by_id.get(fid)
                if pf is None or pf.status in {"resolved", "dismissed"}:
                    continue
                curr_path = renamed_map.get(pf.primary_path, pf.primary_path)
                outcome = completed_outcome_by_path.get(curr_path)
                file_content = content_by_path.get(curr_path, "")
                if outcome is None or not file_content:
                    continue
                prior_checks_done += 1
                numbered, shown_start, shown_end = prior_finding_window(file_content, pf.display_line)
                shown = (shown_start, shown_end)
                if effective_settings.review_engine == "pydantic_ai" and pai_deps is not None:
                    verdict = await verify_prior_finding(pf, file_content, deps=pai_deps, model=pai_model)
                else:
                    messages = [
                        {
                            "role": "system",
                            "content": (
                                "Verify whether the prior review finding is fixed, still present, or unknown in the "
                                "current pinned head file. Respond with JSON only: "
                                '{"status":"fixed|present|unknown","reason":"...","start_line":1,"end_line":1,"quote":"exact line text"}'
                            ),
                        },
                        {
                            "role": "user",
                            "content": (
                                f"Prior finding:\n"
                                f"- Path: {curr_path}\n"
                                f"- Symbol: {pf.canonical_symbol}\n"
                                f"- Root cause: {pf.root_cause}\n\n"
                                f"Current pinned head file ({curr_path}):\n{numbered}"
                            ),
                        },
                    ]
                    try:
                        raw = await llm_client.chat(
                            messages,
                            temperature=0.0,
                            max_tokens=300,
                            model=effective_settings.review_model,
                            metadata={"role": "prior_finding_check", "path": curr_path},
                        )
                        raw_block = review_service._extract_json_block(raw)
                        parsed = json.loads(raw_block) if raw_block is not None else None
                        verdict = PriorFindingCheckVerdict.model_validate(parsed) if isinstance(parsed, dict) else PriorFindingCheckVerdict(status="unknown", reason="malformed response")
                        if not validate_prior_finding_check(verdict, file_content, shown=shown):
                            verdict = PriorFindingCheckVerdict(status="unknown", reason="invalid line range or quote")
                    except Exception:
                        verdict = PriorFindingCheckVerdict(status="unknown", reason="verification check failed")

                if verdict.status == "fixed" and validate_prior_finding_check(verdict, file_content, shown=shown):
                    resolved_fps.add(pf.fingerprint)
                    resolution_details[pf.fingerprint] = {
                        "commit_sha": snapshot.head_sha,
                        "path": curr_path,
                        "start_line": verdict.start_line,
                        "end_line": verdict.end_line,
                        "reason": verdict.reason,
                    }
                elif verdict.status == "present" and validate_prior_finding_check(verdict, file_content, shown=shown):
                    outcome.candidates.append(
                        FindingCandidate(
                            category=pf.category,
                            severity=pf.severity,
                            canonical_symbol=pf.canonical_symbol,
                            root_cause=pf.root_cause,
                            primary_path=curr_path,
                            display_line=verdict.start_line,
                            evidence_anchors=[curr_path],
                            verified=True,
                            message=verdict.reason or pf.root_cause,
                        )
                    )
                    reobserved_any = True

            if resolved_fps or reobserved_any:
                reconciliation = reconcile(
                    prior_findings,
                    task_outcomes,
                    snapshot,
                    removed_paths=removed_paths,
                    renamed_map=renamed_map,
                    resolved_fingerprints=resolved_fps,
                    resolution_details=resolution_details,
                )

        await findings_repo.save_reconciliation(scope, reconciliation)

        # Incorporate carried blockers / unresolved findings and RE-RENDER the full summary table.
        from pr_review_agent.policy import ReviewFacts, decide

        if reconciliation.carried_findings or reconciliation.has_uncertain_prior_blocker or reconciliation.resolved_findings:
            if engine_facts is not None and engine_plan is not None:
                from pr_review_agent.verification import render_concise_review

                facts = engine_facts.model_copy(
                    update={
                        "uncertain_prior_blocker": engine_facts.uncertain_prior_blocker or reconciliation.has_uncertain_prior_blocker,
                        "has_carried_confirmed_blocker": reconciliation.has_carried_confirmed_blocker,
                        "has_open_finding": engine_facts.has_open_finding or reconciliation.has_open_finding,
                        "open_high_or_critical_unverified": (
                            engine_facts.open_high_or_critical_unverified or reconciliation.has_open_carried_high_unverified
                        ),
                    }
                )
                reconciled_decision = decide(facts)
                re_rendered_body = render_concise_review(
                    recommendation=reconciled_decision.recommendation,
                    coverage=reconciled_decision.coverage,
                    plan=engine_plan,
                    carried_count=len(reconciliation.carried_findings),
                    resolved_count=len(reconciliation.resolved_findings),
                    limitations=engine_limitations,
                    carried_findings=reconciliation.carried_findings,
                    resolved_findings=reconciliation.resolved_findings,
                )
                review = review.model_copy(
                    update={
                        "coverage": reconciled_decision.coverage,
                        "recommendation": reconciled_decision.recommendation,
                        "event": reconciled_decision.github_event,
                        "reasons": reconciled_decision.reasons,
                        "body": re_rendered_body,
                    }
                )
            else:
                completed_a = [a for a in review.analyses if not a.errored and not a.skipped]
                failed_a = [a for a in review.analyses if a.errored]
                skipped_a = [a for a in review.analyses if a.skipped]
                all_current_issues = [issue for a in completed_a for issue in a.issues]
                facts = ReviewFacts(
                    eligible_count=max(1, len(review.analyses)),
                    completed_count=len(completed_a),
                    failed_count=len(failed_a),
                    skipped_required_count=len(skipped_a),
                    coverage_override=review.coverage,
                    uncertain_prior_blocker=reconciliation.has_uncertain_prior_blocker,
                    has_carried_confirmed_blocker=reconciliation.has_carried_confirmed_blocker,
                    has_open_finding=reconciliation.has_open_finding or bool(all_current_issues),
                    open_high_or_critical_unverified=(
                        reconciliation.has_open_carried_high_unverified
                        or any(i.severity in {"high", "critical"} for i in all_current_issues)
                    ),
                    publication_mode=effective_settings.publication_mode,
                    post_review_summary=effective_settings.post_review_summary,
                    allow_blocking=effective_settings.publication_mode in {"blocking", "approval"},
                    allow_auto_approve=effective_settings.publication_mode == "approval",
                )
                reconciled_decision = decide(facts)
                comments, overflow = review_service._build_inline_comments(completed_a)
                re_rendered_body = review_service._compose_structured_summary(
                    decision=reconciled_decision,
                    executive_summary=review_service._fallback_executive_summary(
                        decision=reconciled_decision,
                        completed_analyses=completed_a,
                        failed_analyses=failed_a,
                        skipped_analyses=skipped_a,
                        overflow_issues=overflow,
                        comments=comments,
                        manifest=manifest,
                    ),
                    analyses=review.analyses,
                    overflow_issues=overflow,
                    comments=comments,
                    manifest=manifest,
                    carried_findings=reconciliation.carried_findings,
                    resolved_findings=reconciliation.resolved_findings,
                )
                review = review.model_copy(
                    update={
                        "coverage": reconciled_decision.coverage,
                        "recommendation": reconciled_decision.recommendation,
                        "event": reconciled_decision.github_event,
                        "reasons": reconciled_decision.reasons,
                        "body": re_rendered_body,
                    }
                )

        rt.reviews[run_id] = review
        if review.event is None:
            logger.info(
                "Review publication suppressed owner=%s repo=%s pr=%s recommendation=%s coverage=%s",
                state.owner,
                state.repo,
                state.pr_number,
                review.recommendation,
                review.coverage,
            )
            return {
                "completed_task_ids": completed_ids,
                "failed_task_ids": failed_ids,
                "coverage": review.coverage,
                "recommendation": review.recommendation,
                "github_event": None,
                "decision_reasons": review.reasons,
                "skip_processing": True,
                "skip_reason": "; ".join(review.reasons) or "suppressed",
            }

        return {
            "completed_task_ids": completed_ids,
            "failed_task_ids": failed_ids,
            "coverage": review.coverage,
            "recommendation": review.recommendation,
            "github_event": review.event,
            "decision_reasons": review.reasons,
        }

    async def post_review(state: PRReviewGraphState) -> dict[str, Any]:
        run_id = _run_key(state)
        review = rt.reviews.get(run_id)
        if review is None or state.github_event is None:
            return {}
        token = rt.tokens[run_id]
        pr_context = rt.pr_contexts[run_id]
        effective_settings = rt.effective_settings[run_id]
        snapshot = Snapshot(
            scope=Scope(
                installation_id=state.installation_id,
                repository_id=state.repository_id or f"{state.owner}/{state.repo}",
                pr_number=state.pr_number,
            ),
            base_sha=pr_context.base_sha or state.base_sha,
            merge_base_sha=pr_context.merge_base_sha or pr_context.base_sha or state.base_sha,
            head_sha=pr_context.head_sha or state.head_sha,
        )
        decision = Decision(
            coverage=state.coverage,
            recommendation=state.recommendation,
            github_event=state.github_event,
            reasons=state.decision_reasons,
        )
        receipt = await pub.publish(
            run_id,
            decision,
            review=review,
            owner=state.owner,
            repo=state.repo,
            snapshot=snapshot,
            installation_token=token,
            publication_mode=effective_settings.publication_mode,
            lease=rt.leases.get(run_id),
        )
        rt.receipts[run_id] = receipt
        logger.info(
            "Publication intent finished owner=%s repo=%s pr=%s op=%s state=%s",
            state.owner,
            state.repo,
            state.pr_number,
            receipt.operation_id,
            receipt.state,
        )
        return {"publication_intent_id": receipt.operation_id}

    builder = StateGraph(PRReviewGraphState)
    builder.add_node("initialize_context", initialize_context)
    builder.add_node("fetch_installation_token", fetch_installation_token)
    builder.add_node("fetch_pull_request_context", fetch_pull_request_context)
    builder.add_node("resolve_effective_settings", resolve_effective_settings)
    builder.add_node("apply_pr_rules", apply_pr_rules)
    builder.add_node("determine_incremental_scope", determine_incremental_scope)
    builder.add_node("fetch_reviewable_files", fetch_reviewable_files)
    builder.add_node("generate_review", generate_review)
    builder.add_node("post_review", post_review)

    builder.add_edge(START, "initialize_context")
    builder.add_edge("initialize_context", "fetch_installation_token")
    builder.add_edge("fetch_installation_token", "fetch_pull_request_context")
    builder.add_conditional_edges("fetch_pull_request_context", route_after_fetch_pr_context)
    builder.add_edge("resolve_effective_settings", "apply_pr_rules")
    builder.add_conditional_edges("apply_pr_rules", route_after_rule_evaluation)
    builder.add_conditional_edges("determine_incremental_scope", route_after_incremental_scope)
    builder.add_conditional_edges("fetch_reviewable_files", route_after_file_fetch)
    builder.add_conditional_edges("generate_review", route_after_review_generation)
    builder.add_edge("post_review", END)

    compiled = builder.compile(checkpointer=checkpointer)
    compiled.runtime = rt  # type: ignore[attr-defined]
    compiled.task_store = tasks  # type: ignore[attr-defined]
    compiled.publication_store = pub_store  # type: ignore[attr-defined]
    compiled.finding_store = findings_repo  # type: ignore[attr-defined]
    compiled.publisher = pub  # type: ignore[attr-defined]
    return compiled
