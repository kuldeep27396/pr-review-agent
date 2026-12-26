from __future__ import annotations

import hashlib
import hmac
from typing import Any

from pr_review_agent.config import Settings, get_settings
from pr_review_agent.findings import FindingStore, InMemoryFindingStore
from pr_review_agent.github import GitHubClient
from pr_review_agent.jobs import (
    InMemoryJobStore,
    JobStore,
    Lease,
    PostgresJobStore,
    RunResult,
)
from pr_review_agent.llm import LLMClient
from pr_review_agent.logging_utils import configure_logging
from pr_review_agent.models import (
    ChangedFile,
    IssueCommentWebhookPayload,
    PullRequestWebhookPayload,
    ReviewCommentContext,
    ReviewCommentWebhookPayload,
    ReviewOutput,
    Scope,
    Snapshot,
)
from pr_review_agent.policy import Decision, resolve_policy
from pr_review_agent.pr_review_graph import (
    GraphRuntime,
    PRReviewGraphState,
    build_pr_review_graph,
    initial_state_from_payload,
)
from pr_review_agent.publication import (
    InMemoryPublicationStore,
    InMemoryTaskResultStore,
    PublicationStore,
    Publisher,
    TaskResultStore,
)
from pr_review_agent.review import ReviewService


class AppContext:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        job_store: JobStore | None = None,
        publication_store: PublicationStore | None = None,
        task_store: TaskResultStore | None = None,
        finding_store: FindingStore | None = None,
        checkpointer: Any = None,
        pydantic_ai_model: Any = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.logger = configure_logging(self.settings.log_level, self.settings.log_format)
        self.github_client = GitHubClient(self.settings, self.logger)
        self.llm_client = LLMClient(self.settings, self.logger)
        self.checkpointer = checkpointer
        self.pydantic_ai_model = pydantic_ai_model
        self.durable_queue_enabled = bool(job_store is not None or self.settings.database_url)
        if job_store is not None:
            self.job_store: JobStore = job_store
        elif self.settings.database_url:
            self.job_store = PostgresJobStore(
                self.settings.database_url,
                max_attempts=self.settings.worker_max_attempts,
            )
        else:
            self.job_store = InMemoryJobStore(max_attempts=self.settings.worker_max_attempts)
        self.publication_store: PublicationStore = publication_store or InMemoryPublicationStore()
        self.task_store: TaskResultStore = task_store or InMemoryTaskResultStore()
        self.finding_store: FindingStore = finding_store or InMemoryFindingStore()
        self.publisher = Publisher(
            self.github_client,
            self.publication_store,
            self.logger,
            expected_bot_login=self.settings.github_bot_login or None,
            job_store=self.job_store if self.durable_queue_enabled else None,
        )
        self.graph_runtime = GraphRuntime()
        self.rebuild_graph()

    def rebuild_graph(self) -> None:
        self.pr_review_graph = build_pr_review_graph(
            self.settings,
            self.github_client,
            self.llm_client,
            self.logger,
            checkpointer=self.checkpointer,
            task_store=self.task_store,
            publication_store=self.publication_store,
            finding_store=self.finding_store,
            publisher=self.publisher,
            runtime=self.graph_runtime,
            job_store=self.job_store if self.durable_queue_enabled else None,
            pydantic_ai_model=self.pydantic_ai_model,
        )

    async def close(self) -> None:
        await self.github_client.aclose()
        await self.llm_client.aclose()
        await self.job_store.aclose()

    async def evict_inline_runs(self, run_ids: set[str], *, include_pending: bool = False) -> None:
        if self.durable_queue_enabled or not run_ids:
            return
        if isinstance(self.task_store, InMemoryTaskResultStore):
            await self.task_store.evict_runs(run_ids)
        if isinstance(self.publication_store, InMemoryPublicationStore):
            await self.publication_store.evict_runs(run_ids, include_pending=include_pending)

    def verify_signature(self, payload: bytes, signature: str | None) -> bool:
        if not signature or not self.settings.github_webhook_secret:
            return False
        digest = hmac.new(
            self.settings.github_webhook_secret.encode("utf-8"),
            payload,
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(signature, f"sha256={digest}")

    async def execute_review_lease(self, lease: Lease) -> RunResult:
        raw_payload = lease.payload_ref.get("pr_payload")
        if not raw_payload:
            return RunResult(status="failed", error_code="missing_payload_ref")
        payload = PullRequestWebhookPayload.model_validate(raw_payload)
        state = initial_state_from_payload(
            payload,
            lease.run_id,
            run_id=lease.run_id,
            force_full_review=(lease.trigger_type == "rerun"),
        )
        self.graph_runtime.leases[lease.run_id] = lease
        try:
            result_state = await self.pr_review_graph.ainvoke(
                state,
                config={"configurable": {"thread_id": lease.run_id}},
            )
            receipt = self.graph_runtime.receipts.get(lease.run_id)
            if isinstance(result_state, dict) and result_state.get("skip_reason") == "snapshot_changed":
                return RunResult(status="superseded", error_code="snapshot_changed")
            if receipt is not None and receipt.state == "superseded":
                return RunResult(status="superseded", error_code="review_superseded")
            if receipt is not None and receipt.state in {"publishing", "ambiguous"}:
                return RunResult(status="retry", error_code="review_reconciliation_required")
        finally:
            self.graph_runtime.clear_run(lease.run_id)
        return RunResult(status="succeeded")

    async def resume(self, run_id: str) -> RunResult:
        rec = await self.job_store.get_run(run_id)
        if rec is None:
            return RunResult(status="failed", error_code="run_not_found")
        raw_payload = rec.payload_ref.get("pr_payload")
        if not raw_payload:
            return RunResult(status="failed", error_code="missing_payload_ref")
        payload = PullRequestWebhookPayload.model_validate(raw_payload)
        state = initial_state_from_payload(
            payload,
            run_id,
            run_id=run_id,
            force_full_review=(rec.trigger_type == "rerun"),
        )
        try:
            await self.pr_review_graph.ainvoke(
                state,
                config={"configurable": {"thread_id": run_id}},
            )
            return RunResult(status="succeeded")
        finally:
            self.graph_runtime.clear_run(run_id)

    async def execute_rerun_lease(self, lease: Lease) -> RunResult:
        raw_issue = lease.payload_ref.get("issue_comment_payload")
        if raw_issue:
            payload = IssueCommentWebhookPayload.model_validate(raw_issue)
            command_text = str(lease.payload_ref.get("prompt") or "")
            return await self.run_issue_comment_rerun(
                payload,
                lease.run_id,
                command_text,
                lease=lease,
            )
        return await self.execute_review_lease(lease)

    async def run_issue_comment_rerun(
        self,
        payload: IssueCommentWebhookPayload,
        run_id: str,
        command_text: str,
        *,
        lease: Lease | None = None,
    ) -> RunResult:
        owner = payload.repository.owner.login
        repo = payload.repository.name
        pr_number = payload.issue.number
        installation_id = payload.installation.id

        try:
            if payload.comment.user is not None and payload.comment.user.type == "Bot":
                return RunResult(status="succeeded")

            installation_token = await self.github_client.get_installation_token(installation_id)
            pr_context = await self.github_client.get_pull_request(
                owner,
                repo,
                pr_number,
                installation_token,
            )
            if pr_context.state != "open":
                return RunResult(status="superseded", error_code="pr_closed")
            fetched_snapshot = Snapshot(
                scope=Scope(
                    installation_id=installation_id,
                    repository_id=f"{owner}/{repo}",
                    pr_number=pr_number,
                ),
                base_sha=pr_context.base_sha,
                merge_base_sha=pr_context.merge_base_sha or pr_context.base_sha,
                head_sha=pr_context.head_sha,
            )
            if lease is not None:
                if not await self.job_store.pin_snapshot(lease, fetched_snapshot):
                    return RunResult(status="superseded", error_code="snapshot_changed")
                lease = lease.model_copy(
                    update={
                        "base_sha": lease.base_sha or fetched_snapshot.base_sha,
                        "merge_base_sha": lease.merge_base_sha or fetched_snapshot.merge_base_sha,
                        "head_sha": lease.head_sha or fetched_snapshot.head_sha,
                    }
                )
            synthetic_pr_payload = PullRequestWebhookPayload.model_validate(
                {
                    "action": "synchronize",
                    "pull_request": {
                        "number": pr_context.number,
                        "title": pr_context.title,
                        "body": pr_context.body,
                        "html_url": pr_context.html_url,
                        "head": {"sha": pr_context.head_sha, "ref": pr_context.head_ref},
                        "base": {"sha": pr_context.base_sha, "ref": pr_context.base_ref}
                        if pr_context.base_sha
                        else None,
                    },
                    "repository": payload.repository.model_dump(),
                    "installation": payload.installation.model_dump(),
                }
            )
            state = initial_state_from_payload(
                synthetic_pr_payload,
                run_id,
                run_id=run_id,
                force_full_review=True,
            ).model_copy(update={"merge_base_sha": fetched_snapshot.merge_base_sha})
            if lease is not None:
                self.graph_runtime.leases[run_id] = lease
            result_state = await self.pr_review_graph.ainvoke(
                state,
                config={"configurable": {"thread_id": run_id}},
            )
            skip_reason = result_state.get("skip_reason") if isinstance(result_state, dict) else ""
            if skip_reason == "snapshot_changed":
                return RunResult(status="superseded", error_code="snapshot_changed")
            receipt = self.graph_runtime.receipts.get(run_id)
            if receipt is not None and receipt.state == "superseded":
                return RunResult(status="superseded", error_code="review_superseded")
            if receipt is not None and receipt.state in {"publishing", "ambiguous"}:
                return RunResult(status="retry", error_code="review_reconciliation_required")
            if skip_reason in {"ignored by keyword", "already reviewed commit"}:
                return RunResult(status="succeeded")
            effective_settings = self.graph_runtime.effective_settings.get(run_id) or self.settings
            if effective_settings.publication_mode in ("off", "shadow"):
                return RunResult(status="succeeded")
            review: ReviewOutput | None = self.graph_runtime.reviews.get(run_id)
            review_service = self.create_review_service(effective_settings)
            reply = await review_service.answer_pull_request_comment(command_text, pr_context, review)
            reply_receipt = await self.publisher.publish(
                run_id,
                Decision(coverage="complete", recommendation="no_findings", github_event="COMMENT"),
                review=ReviewOutput(event="COMMENT", body="", comments=[], analyses=[]),
                owner=owner,
                repo=repo,
                snapshot=fetched_snapshot,
                installation_token=installation_token,
                publication_mode=effective_settings.publication_mode,
                lease=lease,
                kind="reply",
                target_key=f"issue-comment:{payload.comment.id}",
                reply_body=reply,
                in_reply_to=None,
            )
            if reply_receipt.state == "superseded":
                return RunResult(status="superseded", error_code="reply_superseded")
            if reply_receipt.state in {"publishing", "ambiguous"}:
                return RunResult(status="retry", error_code="ambiguous_reply_publication")
            self.logger.info(
                "Posted staff review reply owner=%s repo=%s pr=%s reran_review=%s",
                owner,
                repo,
                pr_number,
                review is not None,
            )
            return RunResult(status="succeeded")
        except Exception:
            self.logger.exception(
                "Failed processing issue comment owner=%s repo=%s pr=%s",
                owner,
                repo,
                pr_number,
            )
            return RunResult(status="retry", error_code="rerun_failed")
        finally:
            self.graph_runtime.clear_run(run_id)

    async def execute_answer_lease(self, lease: Lease) -> RunResult:
        raw_payload = lease.payload_ref.get("comment_payload")
        if not raw_payload:
            return RunResult(status="failed", error_code="missing_payload_ref")
        payload = ReviewCommentWebhookPayload.model_validate(raw_payload)
        owner = payload.repository.owner.login
        repo = payload.repository.name
        pr_number = payload.pull_request.number
        installation_token = await self.github_client.get_installation_token(payload.installation.id)
        pr_context = await self.github_client.get_pull_request(owner, repo, pr_number, installation_token)
        trusted_base_sha = pr_context.merge_base_sha or pr_context.base_sha
        effective_settings = await self.resolve_effective_settings(
            owner,
            repo,
            trusted_base_sha,
            installation_token,
            installation_id=payload.installation.id,
            pr_number=pr_number,
        )
        if not effective_settings.enable_conversation or not effective_settings.is_bot_mentioned(payload.comment.body):
            return RunResult(status="succeeded")
        path = payload.comment.path
        content = ""
        if path and pr_context.head_sha:
            content = (
                await self.github_client.get_optional_file_content(
                    owner, repo, path, pr_context.head_sha, installation_token
                )
                or ""
            )
        review_service = self.create_review_service(effective_settings)
        reply = await review_service.answer_review_comment(
            ReviewCommentContext(
                comment_id=payload.comment.id,
                body=payload.comment.body,
                path=path,
                diff_hunk=payload.comment.diff_hunk,
                line=payload.comment.line,
                user_login=payload.comment.user.login if payload.comment.user else "",
                in_reply_to_id=payload.comment.in_reply_to_id,
            ),
            pr_context,
            ChangedFile(
                path=path,
                status="modified",
                additions=0,
                deletions=0,
                patch=payload.comment.diff_hunk,
                content=content,
            ),
        )
        if effective_settings.publication_mode not in ("off", "shadow"):
            target_id = payload.comment.in_reply_to_id or payload.comment.id
            snapshot = Snapshot(
                scope=Scope(
                    installation_id=payload.installation.id,
                    repository_id=f"{owner}/{repo}",
                    pr_number=pr_number,
                ),
                base_sha=pr_context.base_sha,
                merge_base_sha=pr_context.merge_base_sha or pr_context.base_sha,
                head_sha=pr_context.head_sha,
            )
            receipt = await self.publisher.publish(
                lease.run_id,
                Decision(coverage="complete", recommendation="no_findings", github_event="COMMENT"),
                review=ReviewOutput(event="COMMENT", body="", comments=[], analyses=[]),
                owner=owner,
                repo=repo,
                snapshot=snapshot,
                installation_token=installation_token,
                publication_mode=effective_settings.publication_mode,
                lease=lease,
                kind="reply",
                target_key=f"comment:{target_id}",
                reply_body=reply,
                in_reply_to=target_id,
            )
            if receipt.state == "ambiguous":
                return RunResult(status="failed", error_code="ambiguous_reply_publication")
        return RunResult(status="succeeded")

    async def resolve_effective_settings(
        self,
        owner: str,
        repo: str,
        base_sha: str,
        installation_token: str,
        *,
        installation_id: int = 0,
        pr_number: int = 0,
        command_options: dict[str, Any] | None = None,
    ) -> Settings:
        repo_config_text = None
        if base_sha:
            repo_config_text = await self.github_client.get_repo_config_text(
                owner, repo, base_sha, installation_token
            )
        policy = resolve_policy(
            Scope(installation_id=installation_id, repository_id=f"{owner}/{repo}", pr_number=pr_number),
            base_sha=base_sha,
            service_settings=self.settings,
            repo_config_text=repo_config_text,
            command_options=command_options,
        )
        if "repo_base_invalid" in policy.source_layers:
            self.logger.warning("Ignored invalid repo config owner=%s repo=%s base=%s", owner, repo, base_sha)
        return policy.settings

    def create_review_service(self, settings: Settings | None = None) -> ReviewService:
        return ReviewService(settings or self.settings, self.llm_client, self.logger)
