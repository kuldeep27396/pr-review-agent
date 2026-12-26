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
    reconcile,
)
from pr_review_agent.github import GitHubClient
from pr_review_agent.llm import LLMClient
from pr_review_agent.models import (
    AppBaseModel,
    ChangedFile,
    PullRequestContext,
    PullRequestWebhookPayload,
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
        rt.pr_contexts[run_id] = pr_context
        return {
            "base_sha": pr_context.base_sha or state.base_sha,
            "merge_base_sha": pr_context.merge_base_sha or pr_context.base_sha or state.base_sha,
            "head_sha": pr_context.head_sha or state.head_sha,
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

    async def generate_review(state: PRReviewGraphState) -> dict[str, Any]:
        run_id = _run_key(state)
        effective_settings = rt.effective_settings[run_id]
        pr_context = rt.pr_contexts[run_id]
        manifest = rt.manifests.get(run_id)
        files = rt.files.get(run_id, [])

        # Resume awareness: load already completed task results for this run_id.
        prior_results = await tasks.get_all(run_id)
        review_service = ReviewService(effective_settings, llm_client, logger)
        pending_files = [f for f in files if f"file:{f.path}" not in prior_results or prior_results[f"file:{f.path}"].status != "completed"]

        review = await review_service.review_pull_request(
            pending_files if pending_files or not files else [],
            pr_context,
            manifest=manifest,
        )
        if review is None:
            logger.info("No review generated for %s/%s#%s", state.owner, state.repo, state.pr_number)
            return {"skip_processing": True, "skip_reason": "no review generated"}

        completed_ids: list[str] = []
        failed_ids: list[str] = []
        for analysis in review.analyses:
            tid = f"file:{analysis.path}"
            if analysis.errored:
                status: Literal["completed", "failed", "skipped"] = "failed"
                failed_ids.append(tid)
            elif analysis.skipped:
                status = "skipped"
            else:
                status = "completed"
                completed_ids.append(tid)
            await tasks.put(
                StoredTaskResult(
                    run_id=run_id,
                    task_id=tid,
                    status=status,
                    result_summary={
                        "assessment": analysis.assessment,
                        "issue_count": len(analysis.issues),
                        "error_reason": analysis.error_reason,
                    },
                )
            )
        # Preserve prior completed tasks on resume.
        for tid, prior in prior_results.items():
            if prior.status == "completed" and tid not in completed_ids:
                completed_ids.append(tid)

        # Reconcile cross-commit PR findings memory.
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
        prior_findings = await findings_repo.list_findings(scope)
        removed_paths = {f.path for f in files if f.status == "removed"}
        renamed_map = {f.previous_path: f.path for f in files if f.previous_path}
        task_outcomes: list[TaskOutcome] = []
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
        await findings_repo.save_reconciliation(scope, reconciliation)

        # Incorporate carried blockers / unresolved findings into the PR-wide decision.
        from pr_review_agent.policy import ReviewFacts, decide

        if reconciliation.carried_findings or reconciliation.has_uncertain_prior_blocker:
            all_current_issues = [
                issue for a in review.analyses if not a.errored and not a.skipped for issue in a.issues
            ]
            facts = ReviewFacts(
                eligible_count=max(1, len(review.analyses)),
                completed_count=sum(1 for a in review.analyses if not a.errored and not a.skipped),
                failed_count=sum(1 for a in review.analyses if a.errored),
                skipped_required_count=sum(1 for a in review.analyses if a.skipped),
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
            )
            reconciled_decision = decide(facts)
            carried_section = "\n\n### Carried Findings\n\n" + "\n".join(
                f"- `{f.primary_path}:{f.display_line}` [{f.status}/{f.severity}] {f.root_cause}"
                for f in reconciliation.carried_findings
            )
            review = review.model_copy(
                update={
                    "coverage": reconciled_decision.coverage,
                    "recommendation": reconciled_decision.recommendation,
                    "event": reconciled_decision.github_event,
                    "reasons": reconciled_decision.reasons,
                    "body": review.body + (carried_section if reconciliation.carried_findings else ""),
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
    builder.add_edge("fetch_pull_request_context", "resolve_effective_settings")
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
