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
    PullRequestWebhookPayload,
    ReviewCommentContext,
    ReviewCommentWebhookPayload,
    Scope,
)
from pr_review_agent.policy import resolve_policy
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
    ) -> None:
        self.settings = settings or get_settings()
        self.logger = configure_logging(self.settings.log_level, self.settings.log_format)
        self.github_client = GitHubClient(self.settings, self.logger)
        self.llm_client = LLMClient(self.settings, self.logger)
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
            job_store=self.job_store if self.durable_queue_enabled else None,
        )
        self.graph_runtime = GraphRuntime()
        self.pr_review_graph = build_pr_review_graph(
            self.settings,
            self.github_client,
            self.llm_client,
            self.logger,
            checkpointer=checkpointer,
            task_store=self.task_store,
            publication_store=self.publication_store,
            finding_store=self.finding_store,
            publisher=self.publisher,
            runtime=self.graph_runtime,
            job_store=self.job_store if self.durable_queue_enabled else None,
        )

    async def close(self) -> None:
        await self.github_client.aclose()
        await self.llm_client.aclose()
        await self.job_store.aclose()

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
            await self.pr_review_graph.ainvoke(
                state,
                config={"configurable": {"thread_id": lease.run_id}},
            )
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
                user_login=payload.comment.user.login,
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
            await self.github_client.reply_to_review_comment(
                owner, repo, pr_number, target_id, reply, installation_token
            )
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
