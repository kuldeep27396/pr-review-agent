from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from pr_review_agent.app_context import AppContext
from pr_review_agent.config import Settings
from pr_review_agent.jobs import AcceptedEvent, DurabilityUnavailableError, InMemoryJobStore, RunResult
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
from pr_review_agent.policy import Decision
from pr_review_agent.pr_review_graph import PRReviewGraphState, initial_state_from_payload
from pr_review_agent.publication import InMemoryPublicationStore, InMemoryTaskResultStore


def _comment_revision_key(comment_id: int, action: str, updated_at: str | None, body: str) -> str:
    digest = hashlib.sha256((body or "").encode("utf-8")).hexdigest()[:16]
    return f"{comment_id}:{action}:{updated_at or ''}:{digest}"

ValidatedEvent = PullRequestWebhookPayload | ReviewCommentWebhookPayload | IssueCommentWebhookPayload


class RoutedAction(BaseModel):
    action: Literal["review", "rerun", "answer", "skip"]
    reason: str = ""
    prompt: str = ""


def route_event(event: ValidatedEvent, settings: Settings, *, check_bot_alias: bool = True) -> RoutedAction:
    if isinstance(event, PullRequestWebhookPayload):
        if event.action not in settings.webhook_actions:
            return RoutedAction(action="skip", reason=f"unsupported action: {event.action}")
        return RoutedAction(action="review", reason=f"pull_request:{event.action}")

    if isinstance(event, ReviewCommentWebhookPayload):
        if event.action not in {"created", "edited"}:
            return RoutedAction(action="skip", reason=f"unsupported action: {event.action}")
        if event.comment.user is not None and event.comment.user.type == "Bot":
            return RoutedAction(action="skip", reason="bot comment")
        if check_bot_alias:
            if not settings.enable_conversation:
                return RoutedAction(action="skip", reason="conversation disabled")
            if not settings.is_bot_mentioned(event.comment.body):
                return RoutedAction(action="skip", reason="bot not mentioned")
        return RoutedAction(action="answer", reason="review_comment_question", prompt=event.comment.body)

    if isinstance(event, IssueCommentWebhookPayload):
        if event.action not in {"created", "edited"}:
            return RoutedAction(action="skip", reason=f"unsupported action: {event.action}")
        if event.comment.user is not None and event.comment.user.type == "Bot":
            return RoutedAction(action="skip", reason="bot comment")
        if event.issue.pull_request is None:
            return RoutedAction(action="skip", reason="issue comment is not on a pull request")
        command_text = settings.extract_staff_review_prompt(event.comment.body)
        if command_text is None:
            return RoutedAction(action="skip", reason="no staff review command found")
        if not settings.is_authorized_rerun_actor(event.comment.author_association):
            return RoutedAction(action="skip", reason="unauthorized rerun actor")
        return RoutedAction(action="rerun", reason="staff_review_command", prompt=command_text)

    return RoutedAction(action="skip", reason="unsupported event")


class WebhookHandler:
    def __init__(self, context: AppContext) -> None:
        self.context = context

    def root_response(self) -> JSONResponse:
        payload: dict[str, Any] = {
            "name": "GitHub PR Review Agent",
            "description": "Automated PR reviews powered by Python",
            "status": "running",
            "runtime": "python",
        }
        missing = self.context.settings.missing_runtime_variables()
        if missing:
            payload["configuration"] = {
                "status": "incomplete",
                "missing": list(missing),
            }
        return JSONResponse(
            payload
        )

    def health_response(self) -> JSONResponse:
        missing = self.context.settings.missing_runtime_variables()
        status = "healthy" if not missing else "degraded"
        status_code = 200 if not missing else 503
        return JSONResponse(
            {
                "status": status,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "missing_configuration": list(missing),
            },
            status_code=status_code,
        )

    async def handle_webhook(self, request: Request) -> JSONResponse:
        missing = self.context.settings.missing_runtime_variables()
        if missing:
            return JSONResponse(
                {
                    "status": "error",
                    "reason": "runtime not configured",
                    "missing_configuration": list(missing),
                },
                status_code=503,
            )

        body = await request.body()
        signature = request.headers.get("x-hub-signature-256")
        event = request.headers.get("x-github-event")
        delivery_id = (request.headers.get("x-github-delivery") or "").strip()

        if not self.context.verify_signature(body, signature):
            raise HTTPException(status_code=401, detail="Unauthorized")
        if not delivery_id:
            raise HTTPException(status_code=400, detail="Missing x-github-delivery header")

        self.context.logger.info("Received GitHub event=%s delivery=%s", event, delivery_id)

        if event == "pull_request":
            payload = self._parse_payload(PullRequestWebhookPayload, body, "Invalid pull_request payload")
            routed = route_event(payload, self.context.settings)
            if routed.action == "skip":
                return JSONResponse({"status": "ignored", "reason": routed.reason})
            accepted_event = AcceptedEvent(
                installation_id=payload.installation.id,
                delivery_id=delivery_id,
                event_type=event,
                action=payload.action,
                repository_id=f"{payload.repository.owner.login}/{payload.repository.name}",
                pr_number=payload.pull_request.number,
                trigger_type="review",
                base_sha=payload.pull_request.base.sha if payload.pull_request.base else "",
                head_sha=payload.pull_request.head.sha,
                payload_ref={"pr_payload": payload.model_dump(mode="json")},
            )
            return await self._dispatch_event(accepted_event, payload, routed)

        if event == "pull_request_review_comment":
            payload = self._parse_payload(
                ReviewCommentWebhookPayload,
                body,
                "Invalid pull_request_review_comment payload",
            )
            # Defer bot_aliases check until trusted base repo config is resolved.
            routed = route_event(payload, self.context.settings, check_bot_alias=False)
            if routed.action == "skip":
                return JSONResponse({"status": "ignored", "reason": routed.reason})
            accepted_event = AcceptedEvent(
                installation_id=payload.installation.id,
                delivery_id=delivery_id,
                event_type=event,
                action=payload.action,
                repository_id=f"{payload.repository.owner.login}/{payload.repository.name}",
                pr_number=payload.pull_request.number,
                trigger_type="answer",
                base_sha=payload.pull_request.base.sha if payload.pull_request.base else "",
                head_sha=payload.pull_request.head.sha,
                request_id=_comment_revision_key(
                    payload.comment.id,
                    payload.action,
                    payload.comment.updated_at,
                    payload.comment.body,
                ),
                payload_ref={"comment_payload": payload.model_dump(mode="json")},
            )
            return await self._dispatch_event(accepted_event, payload, routed)

        if event == "issue_comment":
            payload = self._parse_payload(
                IssueCommentWebhookPayload,
                body,
                "Invalid issue_comment payload",
            )
            routed = route_event(payload, self.context.settings)
            if routed.action == "skip":
                return JSONResponse({"status": "ignored", "reason": routed.reason})
            accepted_event = AcceptedEvent(
                installation_id=payload.installation.id,
                delivery_id=delivery_id,
                event_type=event,
                action=payload.action,
                repository_id=f"{payload.repository.owner.login}/{payload.repository.name}",
                pr_number=payload.issue.number,
                trigger_type="rerun",
                request_id=_comment_revision_key(
                    payload.comment.id,
                    payload.action,
                    payload.comment.updated_at,
                    payload.comment.body,
                ),
                payload_ref={
                    "issue_comment_payload": payload.model_dump(mode="json"),
                    "prompt": routed.prompt,
                },
            )
            return await self._dispatch_event(accepted_event, payload, routed)

        return JSONResponse({"status": "ignored", "reason": f"unsupported event: {event}"})

    async def _dispatch_event(
        self,
        accepted_event: AcceptedEvent,
        payload: ValidatedEvent,
        routed: RoutedAction,
    ) -> JSONResponse:
        try:
            receipt = await self.context.job_store.accept(accepted_event)
        except DurabilityUnavailableError:
            self.context.logger.error("Durable queue unavailable for delivery=%s", accepted_event.delivery_id)
            return JSONResponse({"status": "error", "reason": "durability unavailable"}, status_code=503)

        if not self.context.durable_queue_enabled and isinstance(self.context.job_store, InMemoryJobStore):
            await self.context.evict_inline_runs(await self.context.job_store.drain_evicted_run_ids())

        if receipt.status == "duplicate":
            return JSONResponse(
                {
                    "status": "duplicate",
                    "delivery_id": receipt.delivery_id,
                    "run_id": receipt.run_id,
                    "generation": receipt.generation,
                },
                status_code=202 if self.context.durable_queue_enabled else 200,
            )

        if self.context.durable_queue_enabled:
            return JSONResponse(
                {
                    "status": "accepted",
                    "delivery_id": receipt.delivery_id,
                    "run_id": receipt.run_id,
                    "generation": receipt.generation,
                },
                status_code=202,
            )

        # Legacy inline execution when no DATABASE_URL / durable store is configured.
        if isinstance(payload, PullRequestWebhookPayload):
            ok = await self.process_pull_request_event(payload, receipt.run_id)
        elif isinstance(payload, ReviewCommentWebhookPayload):
            ok = await self.process_review_comment_event(payload, receipt.run_id)
        else:
            ok = await self.process_issue_comment_event(payload, receipt.run_id, routed.prompt)

        if not ok:
            if isinstance(self.context.job_store, InMemoryJobStore):
                # Keep this run's publication intents: a redelivery reuses its run ID
                # and must reconcile (not re-post) a write whose response was lost.
                # Only permanently pruned runs lose their settled intents.
                evicted = await self.context.job_store.release_failed_inline(
                    accepted_event.installation_id,
                    accepted_event.delivery_id,
                    receipt.run_id,
                )
                drained = await self.context.job_store.drain_evicted_run_ids()
                # Keep this run's task rows too. A redelivery reuses the run ID; a fresh
                # analysis could contradict the review already posted.
                if drained and isinstance(self.context.task_store, InMemoryTaskResultStore):
                    await self.context.task_store.evict_runs(drained)
                if drained and isinstance(self.context.publication_store, InMemoryPublicationStore):
                    await self.context.publication_store.evict_runs(drained)
            return JSONResponse({"status": "error", "reason": "processing failed"}, status_code=500)
        if isinstance(self.context.job_store, InMemoryJobStore):
            await self.context.job_store.mark_inline_succeeded(receipt.run_id)
            evicted = await self.context.job_store.drain_evicted_run_ids()
            await self.context.evict_inline_runs(evicted)
        return JSONResponse({"status": "processed", "run_id": receipt.run_id})

    def _parse_payload(self, model, body: bytes, error_detail: str):
        try:
            return model.model_validate_json(body)
        except ValidationError as exc:
            error_types = [err.get("type", "invalid") for err in exc.errors(include_url=False)]
            message = f"{error_detail}: {len(error_types)} validation error(s)"
            self.context.logger.warning("%s types=%s", message, error_types[:5])
            raise HTTPException(status_code=400, detail=message) from exc

    async def process_pull_request_event(
        self,
        payload: PullRequestWebhookPayload,
        delivery_id: str,
        *,
        force_full_review: bool = False,
    ) -> bool:
        owner = payload.repository.owner.login
        repo = payload.repository.name
        pr_number = payload.pull_request.number

        try:
            state = initial_state_from_payload(
                payload,
                delivery_id,
                run_id=delivery_id,
                force_full_review=force_full_review,
            )
            await self.context.pr_review_graph.ainvoke(
                state,
                config={"configurable": {"thread_id": delivery_id}},
            )
            return True
        except Exception:
            self.context.logger.exception("Failed processing %s/%s#%s", owner, repo, pr_number)
            return False
        finally:
            self.context.graph_runtime.clear_run(delivery_id)

    async def process_review_comment_event(
        self,
        payload: ReviewCommentWebhookPayload,
        delivery_id: str,
    ) -> bool:
        owner = payload.repository.owner.login
        repo = payload.repository.name
        pr_number = payload.pull_request.number
        installation_id = payload.installation.id

        try:
            if payload.comment.user is not None and payload.comment.user.type == "Bot":
                return True

            installation_token = await self.context.github_client.get_installation_token(installation_id)
            pr_context = await self.context.github_client.get_pull_request(
                owner,
                repo,
                pr_number,
                installation_token,
            )
            trusted_base_sha = pr_context.merge_base_sha or pr_context.base_sha
            effective_settings = await self.context.resolve_effective_settings(
                owner,
                repo,
                trusted_base_sha,
                installation_token,
                installation_id=installation_id,
                pr_number=pr_number,
            )
            if not effective_settings.enable_conversation:
                return True
            if not effective_settings.is_bot_mentioned(payload.comment.body):
                return True

            path = payload.comment.path
            content = ""
            if path and pr_context.head_sha:
                content = (
                    await self.context.github_client.get_optional_file_content(
                        owner,
                        repo,
                        path,
                        pr_context.head_sha,
                        installation_token,
                    )
                    or ""
                )

            review_service = self.context.create_review_service(effective_settings)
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
                target_comment_id = payload.comment.in_reply_to_id or payload.comment.id
                snapshot = Snapshot(
                    scope=Scope(
                        installation_id=installation_id,
                        repository_id=f"{owner}/{repo}",
                        pr_number=pr_number,
                    ),
                    base_sha=pr_context.base_sha,
                    merge_base_sha=pr_context.merge_base_sha or pr_context.base_sha,
                    head_sha=pr_context.head_sha,
                )
                receipt = await self.context.publisher.publish(
                    delivery_id,
                    Decision(coverage="complete", recommendation="no_findings", github_event="COMMENT"),
                    review=ReviewOutput(event="COMMENT", body="", comments=[], analyses=[]),
                    owner=owner,
                    repo=repo,
                    snapshot=snapshot,
                    installation_token=installation_token,
                    publication_mode=effective_settings.publication_mode,
                    kind="reply",
                    target_key=f"comment:{target_comment_id}",
                    reply_body=reply,
                    in_reply_to=target_comment_id,
                )
                if receipt.state == "ambiguous":
                    return False
            self.context.logger.info(
                "Processed conversational reply owner=%s repo=%s pr=%s",
                owner,
                repo,
                pr_number,
            )
            return True
        except Exception:
            self.context.logger.exception(
                "Failed processing review comment owner=%s repo=%s pr=%s",
                owner,
                repo,
                pr_number,
            )
            return False

    async def process_issue_comment_event(
        self,
        payload: IssueCommentWebhookPayload,
        delivery_id: str,
        command_text: str,
    ) -> bool:
        result = await self.context.run_issue_comment_rerun(payload, delivery_id, command_text)
        return result.status in {"succeeded", "superseded", "cancelled"}
