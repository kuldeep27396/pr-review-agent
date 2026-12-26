from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from pr_review_agent.app_context import AppContext
from pr_review_agent.config import Settings
from pr_review_agent.jobs import AcceptedEvent, DurabilityUnavailableError, RunResult
from pr_review_agent.models import (
    ChangedFile,
    IssueCommentWebhookPayload,
    PullRequestWebhookPayload,
    ReviewCommentContext,
    ReviewCommentWebhookPayload,
    ReviewOutput,
)
from pr_review_agent.pr_review_graph import PRReviewGraphState, initial_state_from_payload

ValidatedEvent = PullRequestWebhookPayload | ReviewCommentWebhookPayload | IssueCommentWebhookPayload


class RoutedAction(BaseModel):
    action: Literal["review", "rerun", "answer", "skip"]
    reason: str = ""
    prompt: str = ""


def route_event(event: ValidatedEvent, settings: Settings) -> RoutedAction:
    if isinstance(event, PullRequestWebhookPayload):
        if event.action not in settings.webhook_actions:
            return RoutedAction(action="skip", reason=f"unsupported action: {event.action}")
        return RoutedAction(action="review", reason=f"pull_request:{event.action}")

    if isinstance(event, ReviewCommentWebhookPayload):
        if event.action not in {"created", "edited"}:
            return RoutedAction(action="skip", reason=f"unsupported action: {event.action}")
        if event.comment.user.type == "Bot":
            return RoutedAction(action="skip", reason="bot comment")
        if not settings.enable_conversation:
            return RoutedAction(action="skip", reason="conversation disabled")
        if not settings.is_bot_mentioned(event.comment.body):
            return RoutedAction(action="skip", reason="bot not mentioned")
        return RoutedAction(action="answer", reason="review_comment_question", prompt=event.comment.body)

    if isinstance(event, IssueCommentWebhookPayload):
        if event.action not in {"created", "edited"}:
            return RoutedAction(action="skip", reason=f"unsupported action: {event.action}")
        if event.comment.user.type == "Bot":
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
                trigger_type="answer",
                base_sha=payload.pull_request.base.sha if payload.pull_request.base else "",
                head_sha=payload.pull_request.head.sha,
                request_id=str(payload.comment.id),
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
                request_id=f"{payload.comment.id}:{payload.action}",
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
            ok = await self.process_pull_request_event(payload, accepted_event.delivery_id)
        elif isinstance(payload, ReviewCommentWebhookPayload):
            ok = await self.process_review_comment_event(payload, accepted_event.delivery_id)
        else:
            ok = await self.process_issue_comment_event(payload, accepted_event.delivery_id, routed.prompt)

        if not ok:
            return JSONResponse({"status": "error", "reason": "processing failed"}, status_code=500)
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
            if payload.comment.user.type == "Bot":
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
                target_comment_id = payload.comment.in_reply_to_id or payload.comment.id
                await self.context.github_client.reply_to_review_comment(
                    owner,
                    repo,
                    pr_number,
                    target_comment_id,
                    reply,
                    installation_token,
                )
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
        owner = payload.repository.owner.login
        repo = payload.repository.name
        pr_number = payload.issue.number
        installation_id = payload.installation.id

        try:
            if payload.comment.user.type == "Bot":
                return True

            installation_token = await self.context.github_client.get_installation_token(installation_id)
            pr_context = await self.context.github_client.get_pull_request(
                owner,
                repo,
                pr_number,
                installation_token,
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
                delivery_id,
                run_id=delivery_id,
                force_full_review=True,
            )
            await self.context.pr_review_graph.ainvoke(
                state,
                config={"configurable": {"thread_id": delivery_id}},
            )
            review: ReviewOutput | None = self.context.graph_runtime.reviews.get(delivery_id)
            effective_settings = (
                self.context.graph_runtime.effective_settings.get(delivery_id) or self.context.settings
            )
            review_service = self.context.create_review_service(effective_settings)
            reply = await review_service.answer_pull_request_comment(command_text, pr_context, review)
            if effective_settings.publication_mode not in ("off", "shadow"):
                await self.context.github_client.post_issue_comment(
                    owner,
                    repo,
                    pr_number,
                    reply,
                    installation_token,
                )
            self.context.logger.info(
                "Posted staff review reply owner=%s repo=%s pr=%s reran_review=%s",
                owner,
                repo,
                pr_number,
                review is not None,
            )
            return True
        except Exception:
            self.context.logger.exception(
                "Failed processing issue comment owner=%s repo=%s pr=%s",
                owner,
                repo,
                pr_number,
            )
            return False
