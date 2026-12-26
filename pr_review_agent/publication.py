from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from pr_review_agent.jobs import JobStore, Lease
from pr_review_agent.models import (
    GitHubIssueComment,
    GitHubReviewComment,
    GitHubReviewRecord,
    PullRequestContext,
    ReviewOutput,
    Scope,
    Snapshot,
)
from pr_review_agent.policy import Decision, PublicationMode, enforce_publication_mode

PublicationKind = Literal["review", "reply"]
PublicationState = Literal["pending", "publishing", "published", "superseded", "ambiguous", "failed", "skipped"]

_OP_MARKER_RE = re.compile(r"<!--\s*pr-review-agent:op=([a-zA-Z0-9_-]+)\s*-->")


def make_operation_id(run_id: str, kind: PublicationKind, target_key: str) -> str:
    raw = f"{run_id}:{kind}:{target_key}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def operation_marker(operation_id: str) -> str:
    return f"<!-- pr-review-agent:op={operation_id} -->"


def extract_operation_marker(body: str) -> str | None:
    match = _OP_MARKER_RE.search(body or "")
    return match.group(1) if match else None


class StoredTaskResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    task_id: str
    status: Literal["completed", "failed", "skipped"]
    result_summary: dict[str, Any] = Field(default_factory=dict)


class TaskResultStore(Protocol):
    async def put(self, result: StoredTaskResult) -> None: ...
    async def get_all(self, run_id: str) -> dict[str, StoredTaskResult]: ...


class InMemoryTaskResultStore:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._rows: dict[tuple[str, str], StoredTaskResult] = {}

    async def put(self, result: StoredTaskResult) -> None:
        async with self._lock:
            self._rows[(result.run_id, result.task_id)] = result.model_copy(deep=True)

    async def get_all(self, run_id: str) -> dict[str, StoredTaskResult]:
        async with self._lock:
            return {
                task_id: res.model_copy(deep=True)
                for (rid, task_id), res in self._rows.items()
                if rid == run_id
            }

    async def evict_runs(self, run_ids: set[str]) -> None:
        if not run_ids:
            return
        async with self._lock:
            stale = [key for key in self._rows if key[0] in run_ids]
            for key in stale:
                self._rows.pop(key, None)


class PostgresTaskResultStore:
    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def put(self, result: StoredTaskResult) -> None:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    INSERT INTO review_task_results (run_id, task_id, status, result_summary, updated_at)
                    VALUES (%s, %s, %s, %s::jsonb, NOW())
                    ON CONFLICT (run_id, task_id)
                    DO UPDATE SET
                        status = EXCLUDED.status,
                        result_summary = EXCLUDED.result_summary,
                        updated_at = NOW()
                    """,
                    (result.run_id, result.task_id, result.status, json.dumps(result.result_summary)),
                )

    async def get_all(self, run_id: str) -> dict[str, StoredTaskResult]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT run_id, task_id, status, result_summary
                FROM review_task_results
                WHERE run_id = %s
                """,
                (run_id,),
            )
            rows = await cur.fetchall()
            out: dict[str, StoredTaskResult] = {}
            for row in rows:
                summary = row[3] if isinstance(row[3], dict) else json.loads(row[3] or "{}")
                out[row[1]] = StoredTaskResult(
                    run_id=row[0],
                    task_id=row[1],
                    status=row[2],
                    result_summary=summary,
                )
            return out


class PublicationIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: str
    run_id: str
    kind: PublicationKind
    target_key: str
    installation_id: int
    repository_id: str
    pr_number: int
    intended_base_sha: str = ""
    intended_commit_sha: str
    event: str | None = None
    state: PublicationState = "pending"
    remote_id: str | None = None
    post_write_head_drift: bool = False
    error_code: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class PublicationReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: str
    run_id: str
    kind: PublicationKind
    target_key: str
    state: PublicationState
    remote_id: str | None = None
    intended_commit_sha: str
    post_write_head_drift: bool = False
    reconciled: bool = False
    reason: str = ""


class PublicationStore(Protocol):
    async def get_or_create_intent(self, intent: PublicationIntent) -> PublicationIntent: ...
    async def update_state(
        self,
        operation_id: str,
        state: PublicationState,
        *,
        remote_id: str | None = None,
        post_write_head_drift: bool = False,
        error_code: str = "",
    ) -> PublicationIntent: ...
    async def get_by_target(self, run_id: str, kind: PublicationKind, target_key: str) -> PublicationIntent | None: ...


class InMemoryPublicationStore:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._by_op: dict[str, PublicationIntent] = {}
        self._by_target: dict[tuple[str, str, str], str] = {}

    async def get_or_create_intent(self, intent: PublicationIntent) -> PublicationIntent:
        async with self._lock:
            key = (intent.run_id, intent.kind, intent.target_key)
            existing_op = self._by_target.get(key)
            if existing_op is not None:
                return self._by_op[existing_op].model_copy(deep=True)
            stored = intent.model_copy(deep=True)
            self._by_op[stored.operation_id] = stored
            self._by_target[key] = stored.operation_id
            return stored.model_copy(deep=True)

    async def update_state(
        self,
        operation_id: str,
        state: PublicationState,
        *,
        remote_id: str | None = None,
        post_write_head_drift: bool = False,
        error_code: str = "",
    ) -> PublicationIntent:
        async with self._lock:
            rec = self._by_op[operation_id]
            rec.state = state
            if remote_id is not None:
                rec.remote_id = remote_id
            rec.post_write_head_drift = post_write_head_drift
            rec.error_code = error_code
            rec.updated_at = datetime.now(timezone.utc)
            return rec.model_copy(deep=True)

    async def get_by_target(self, run_id: str, kind: PublicationKind, target_key: str) -> PublicationIntent | None:
        async with self._lock:
            op = self._by_target.get((run_id, kind, target_key))
            if op is None:
                return None
            return self._by_op[op].model_copy(deep=True)

    async def evict_runs(self, run_ids: set[str], *, include_pending: bool = False) -> None:
        if not run_ids:
            return
        removable = {"published", "skipped", "superseded", "failed"}
        if include_pending:
            removable.add("pending")
        async with self._lock:
            for op_id, intent in list(self._by_op.items()):
                if intent.run_id in run_ids and intent.state in removable:
                    self._by_op.pop(op_id, None)
                    self._by_target.pop((intent.run_id, intent.kind, intent.target_key), None)


class PostgresPublicationStore:
    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def get_or_create_intent(self, intent: PublicationIntent) -> PublicationIntent:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    """
                    SELECT operation_id, run_id, kind, target_key, installation_id, repository_id,
                           pr_number, intended_base_sha, intended_commit_sha, event, state,
                           remote_id, post_write_head_drift, error_code, created_at, updated_at
                    FROM review_publications
                    WHERE run_id = %s AND kind = %s AND target_key = %s
                    """,
                    (intent.run_id, intent.kind, intent.target_key),
                )
                row = await cur.fetchone()
                if row is not None:
                    return self._row_to_intent(row)
                await conn.execute(
                    """
                    INSERT INTO review_publications (
                        operation_id, run_id, kind, target_key, installation_id, repository_id,
                        pr_number, intended_base_sha, intended_commit_sha, event, state
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        intent.operation_id,
                        intent.run_id,
                        intent.kind,
                        intent.target_key,
                        intent.installation_id,
                        intent.repository_id,
                        intent.pr_number,
                        intent.intended_base_sha,
                        intent.intended_commit_sha,
                        intent.event,
                        intent.state,
                    ),
                )
                return intent.model_copy(deep=True)

    async def update_state(
        self,
        operation_id: str,
        state: PublicationState,
        *,
        remote_id: str | None = None,
        post_write_head_drift: bool = False,
        error_code: str = "",
    ) -> PublicationIntent:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    """
                    UPDATE review_publications
                    SET state = %s,
                        remote_id = COALESCE(%s, remote_id),
                        post_write_head_drift = %s,
                        error_code = %s,
                        updated_at = NOW()
                    WHERE operation_id = %s
                    RETURNING operation_id, run_id, kind, target_key, installation_id, repository_id,
                              pr_number, intended_base_sha, intended_commit_sha, event, state,
                              remote_id, post_write_head_drift, error_code, created_at, updated_at
                    """,
                    (state, remote_id, post_write_head_drift, error_code, operation_id),
                )
                return self._row_to_intent(await cur.fetchone())

    async def get_by_target(self, run_id: str, kind: PublicationKind, target_key: str) -> PublicationIntent | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT operation_id, run_id, kind, target_key, installation_id, repository_id,
                       pr_number, intended_base_sha, intended_commit_sha, event, state,
                       remote_id, post_write_head_drift, error_code, created_at, updated_at
                FROM review_publications
                WHERE run_id = %s AND kind = %s AND target_key = %s
                """,
                (run_id, kind, target_key),
            )
            row = await cur.fetchone()
            return self._row_to_intent(row) if row else None

    @staticmethod
    def _row_to_intent(row: Any) -> PublicationIntent:
        return PublicationIntent(
            operation_id=row[0],
            run_id=row[1],
            kind=row[2],
            target_key=row[3],
            installation_id=row[4],
            repository_id=row[5],
            pr_number=row[6],
            intended_base_sha=row[7],
            intended_commit_sha=row[8],
            event=row[9],
            state=row[10],
            remote_id=row[11],
            post_write_head_drift=bool(row[12]),
            error_code=row[13],
            created_at=row[14],
            updated_at=row[15],
        )


def find_matching_remote_review(
    reviews: list[GitHubReviewRecord],
    *,
    operation_id: str,
    commit_id: str,
    expected_bot_login: str | None = None,
) -> tuple[Literal["none", "matched", "ambiguous"], str | None]:
    matches: list[GitHubReviewRecord] = []
    for record in reviews:
        marker = extract_operation_marker(record.body or "")
        if marker != operation_id:
            continue
        # Require app/bot identity; ignore identical markers posted by arbitrary users.
        user = record.user
        if user is None or user.type != "Bot":
            continue
        if expected_bot_login and user.login.lower() != expected_bot_login.lower():
            continue
        matches.append(record)

    if not matches:
        return "none", None
    if len(matches) > 1:
        return "ambiguous", None
    match = matches[0]
    if match.commit_id and match.commit_id != commit_id:
        return "ambiguous", None
    remote_id = str(match.id) if match.id is not None else f"op:{operation_id}"
    return "matched", remote_id


def find_matching_remote_reply(
    comments: list[GitHubReviewComment],
    *,
    operation_id: str,
    in_reply_to: int,
    expected_bot_login: str | None = None,
) -> tuple[Literal["none", "matched", "ambiguous"], str | None]:
    matches: list[GitHubReviewComment] = []
    for comment in comments:
        if extract_operation_marker(comment.body or "") != operation_id:
            continue
        if comment.user is None or comment.user.type != "Bot":
            continue
        if expected_bot_login and comment.user.login.lower() != expected_bot_login.lower():
            continue
        if comment.in_reply_to_id != in_reply_to:
            continue
        matches.append(comment)

    if not matches:
        return "none", None
    if len(matches) > 1:
        return "ambiguous", None
    return "matched", str(matches[0].id)


def find_matching_remote_issue_comment(
    comments: list[GitHubIssueComment],
    *,
    operation_id: str,
    expected_bot_login: str | None = None,
) -> tuple[Literal["none", "matched", "ambiguous"], str | None]:
    matches: list[GitHubIssueComment] = []
    for comment in comments:
        if extract_operation_marker(comment.body or "") != operation_id:
            continue
        if comment.user is None or comment.user.type != "Bot":
            continue
        if expected_bot_login and comment.user.login.lower() != expected_bot_login.lower():
            continue
        matches.append(comment)

    if not matches:
        return "none", None
    if len(matches) > 1:
        return "ambiguous", None
    return "matched", str(matches[0].id)


class Publisher:
    def __init__(
        self,
        github_client: Any,
        store: PublicationStore,
        logger: Any,
        *,
        expected_bot_login: str | None = None,
        job_store: JobStore | None = None,
    ) -> None:
        self.github_client = github_client
        self.store = store
        self.logger = logger
        self.expected_bot_login = expected_bot_login
        self.job_store = job_store

    async def _lookup_remote(
        self,
        *,
        kind: PublicationKind,
        target_key: str,
        operation_id: str,
        owner: str,
        repo: str,
        pr_number: int,
        installation_token: str,
        commit_id: str,
        in_reply_to: int | None,
    ) -> tuple[Literal["none", "matched", "ambiguous"], str | None]:
        if kind == "review":
            existing_reviews = await self.github_client.list_reviews(
                owner, repo, pr_number, installation_token
            )
            return find_matching_remote_review(
                existing_reviews,
                operation_id=operation_id,
                commit_id=commit_id,
                expected_bot_login=self.expected_bot_login,
            )
        if kind == "reply" and target_key.startswith("issue-comment:"):
            if hasattr(self.github_client, "list_issue_comments"):
                existing_issue_comments = await self.github_client.list_issue_comments(
                    owner, repo, pr_number, installation_token
                )
                if isinstance(existing_issue_comments, list):
                    return find_matching_remote_issue_comment(
                        existing_issue_comments,
                        operation_id=operation_id,
                        expected_bot_login=self.expected_bot_login,
                    )
            return "none", None
        if kind == "reply" and hasattr(self.github_client, "list_review_comments"):
            if not in_reply_to or in_reply_to <= 0:
                raise ValueError("review comment reply requires a positive in_reply_to comment ID")
            existing_comments = await self.github_client.list_review_comments(
                owner, repo, pr_number, installation_token
            )
            if isinstance(existing_comments, list):
                return find_matching_remote_reply(
                    existing_comments,
                    operation_id=operation_id,
                    in_reply_to=in_reply_to,
                    expected_bot_login=self.expected_bot_login,
                )
        return "none", None

    async def _verify_publish_preconditions(
        self,
        *,
        intent: PublicationIntent,
        run_id: str,
        kind: PublicationKind,
        target_key: str,
        owner: str,
        repo: str,
        snapshot: Snapshot,
        installation_token: str,
        publication_mode: PublicationMode,
        lease: Lease | None,
        emergency_off_check: Any,
    ) -> PublicationReceipt | None:
        if emergency_off_check is not None and emergency_off_check():
            await self.store.update_state(intent.operation_id, "skipped", error_code="emergency_off")
            return PublicationReceipt(
                operation_id=intent.operation_id,
                run_id=run_id,
                kind=kind,
                target_key=target_key,
                state="skipped",
                intended_commit_sha=snapshot.head_sha,
                reason="emergency publication switch disabled",
            )
        if publication_mode in ("off", "shadow"):
            await self.store.update_state(intent.operation_id, "skipped", error_code=f"mode_{publication_mode}")
            return PublicationReceipt(
                operation_id=intent.operation_id,
                run_id=run_id,
                kind=kind,
                target_key=target_key,
                state="skipped",
                intended_commit_sha=snapshot.head_sha,
                reason=f"suppressed by mode {publication_mode}",
            )
        if self.job_store is not None:
            if lease is not None and not await self.job_store.heartbeat(lease):
                await self.store.update_state(intent.operation_id, "superseded", error_code="lease_lost")
                return PublicationReceipt(
                    operation_id=intent.operation_id,
                    run_id=run_id,
                    kind=kind,
                    target_key=target_key,
                    state="superseded",
                    intended_commit_sha=snapshot.head_sha,
                    reason="lease no longer active",
                )
            if not await self.job_store.is_latest_generation(run_id):
                await self.store.update_state(intent.operation_id, "superseded", error_code="stale_generation")
                return PublicationReceipt(
                    operation_id=intent.operation_id,
                    run_id=run_id,
                    kind=kind,
                    target_key=target_key,
                    state="superseded",
                    intended_commit_sha=snapshot.head_sha,
                    reason="newer run superseded this generation",
                )
        current_pr: PullRequestContext = await self.github_client.get_pull_request(
            owner, repo, snapshot.scope.pr_number, installation_token
        )
        if current_pr.state != "open":
            await self.store.update_state(intent.operation_id, "superseded", error_code="pr_closed")
            return PublicationReceipt(
                operation_id=intent.operation_id,
                run_id=run_id,
                kind=kind,
                target_key=target_key,
                state="superseded",
                intended_commit_sha=snapshot.head_sha,
                reason="pull request is no longer open",
            )
        if current_pr.head_sha != snapshot.head_sha or (
            snapshot.base_sha and current_pr.base_sha and current_pr.base_sha != snapshot.base_sha
        ):
            await self.store.update_state(intent.operation_id, "superseded", error_code="snapshot_changed")
            return PublicationReceipt(
                operation_id=intent.operation_id,
                run_id=run_id,
                kind=kind,
                target_key=target_key,
                state="superseded",
                intended_commit_sha=snapshot.head_sha,
                reason="PR base or head changed before publication",
            )
        return None

    async def publish(
        self,
        run_id: str,
        decision: Decision,
        *,
        review: ReviewOutput,
        owner: str,
        repo: str,
        snapshot: Snapshot,
        installation_token: str,
        publication_mode: PublicationMode,
        lease: Lease | None = None,
        kind: PublicationKind = "review",
        target_key: str = "summary",
        reply_body: str | None = None,
        in_reply_to: int | None = None,
        emergency_off_check: Any = None,
    ) -> PublicationReceipt:
        op_id = make_operation_id(run_id, kind, target_key)
        guarded_event = enforce_publication_mode(
            decision.github_event,
            publication_mode,
            allow_blocking=publication_mode in {"blocking", "approval"},
            allow_auto_approve=publication_mode == "approval",
        )
        intent = await self.store.get_or_create_intent(
            PublicationIntent(
                operation_id=op_id,
                run_id=run_id,
                kind=kind,
                target_key=target_key,
                installation_id=snapshot.scope.installation_id,
                repository_id=str(snapshot.scope.repository_id),
                pr_number=snapshot.scope.pr_number,
                intended_base_sha=snapshot.base_sha,
                intended_commit_sha=snapshot.head_sha,
                event=guarded_event,
            )
        )

        # Fence publication to the exact original scope, base, and head before any shortcut.
        if (
            intent.installation_id != snapshot.scope.installation_id
            or intent.repository_id != str(snapshot.scope.repository_id)
            or intent.pr_number != snapshot.scope.pr_number
            or intent.intended_base_sha != snapshot.base_sha
            or intent.intended_commit_sha != snapshot.head_sha
        ):
            if intent.state == "pending":
                await self.store.update_state(intent.operation_id, "superseded", error_code="snapshot_changed")
            return PublicationReceipt(
                operation_id=intent.operation_id,
                run_id=run_id,
                kind=kind,
                target_key=target_key,
                state="superseded",
                intended_commit_sha=intent.intended_commit_sha,
                reason="intent snapshot does not match requested snapshot",
            )

        if intent.state == "published":
            return PublicationReceipt(
                operation_id=intent.operation_id,
                run_id=run_id,
                kind=kind,
                target_key=target_key,
                state="published",
                remote_id=intent.remote_id,
                intended_commit_sha=intent.intended_commit_sha,
                reconciled=True,
                reason="already published",
            )

        # Uncertain prior writes may perform lookup-only reconciliation; never re-POST.
        if intent.state in {"publishing", "ambiguous"}:
            try:
                match_status, found_id = await self._lookup_remote(
                    kind=kind,
                    target_key=target_key,
                    operation_id=intent.operation_id,
                    owner=owner,
                    repo=repo,
                    pr_number=snapshot.scope.pr_number,
                    installation_token=installation_token,
                    commit_id=intent.intended_commit_sha,
                    in_reply_to=in_reply_to,
                )
            except Exception:
                match_status, found_id = "none", None
            if match_status == "matched":
                await self.store.update_state(intent.operation_id, "published", remote_id=found_id)
                return PublicationReceipt(
                    operation_id=intent.operation_id,
                    run_id=run_id,
                    kind=kind,
                    target_key=target_key,
                    state="published",
                    remote_id=found_id,
                    intended_commit_sha=intent.intended_commit_sha,
                    reconciled=True,
                    reason="reconciled uncertain remote write",
                )
            await self.store.update_state(
                intent.operation_id,
                "ambiguous",
                error_code="ambiguous_remote_match" if match_status == "ambiguous" else "uncertain_write_pending_reconciliation",
            )
            return PublicationReceipt(
                operation_id=intent.operation_id,
                run_id=run_id,
                kind=kind,
                target_key=target_key,
                state="ambiguous",
                intended_commit_sha=intent.intended_commit_sha,
                reason="uncertain prior write; lookup-only reconciliation found no unique match",
            )

        if guarded_event is None or publication_mode in ("off", "shadow"):
            await self.store.update_state(intent.operation_id, "skipped", error_code=f"mode_{publication_mode}")
            return PublicationReceipt(
                operation_id=intent.operation_id,
                run_id=run_id,
                kind=kind,
                target_key=target_key,
                state="skipped",
                intended_commit_sha=snapshot.head_sha,
                reason=f"suppressed by mode {publication_mode}",
            )

        blocked = await self._verify_publish_preconditions(
            intent=intent,
            run_id=run_id,
            kind=kind,
            target_key=target_key,
            owner=owner,
            repo=repo,
            snapshot=snapshot,
            installation_token=installation_token,
            publication_mode=publication_mode,
            lease=lease,
            emergency_off_check=emergency_off_check,
        )
        if blocked is not None:
            return blocked

        is_issue_comment_reply = kind == "reply" and target_key.startswith("issue-comment:")
        if kind == "reply" and not is_issue_comment_reply and (not in_reply_to or in_reply_to <= 0):
            raise ValueError("review comment reply requires a positive in_reply_to comment ID")

        match_status, remote_id = await self._lookup_remote(
            kind=kind,
            target_key=target_key,
            operation_id=intent.operation_id,
            owner=owner,
            repo=repo,
            pr_number=snapshot.scope.pr_number,
            installation_token=installation_token,
            commit_id=snapshot.head_sha,
            in_reply_to=in_reply_to,
        )
        if match_status == "matched":
            await self.store.update_state(intent.operation_id, "published", remote_id=remote_id)
            return PublicationReceipt(
                operation_id=intent.operation_id,
                run_id=run_id,
                kind=kind,
                target_key=target_key,
                state="published",
                remote_id=remote_id,
                intended_commit_sha=snapshot.head_sha,
                reconciled=True,
                reason="reconciled existing remote operation",
            )
        if match_status == "ambiguous":
            await self.store.update_state(intent.operation_id, "ambiguous", error_code="ambiguous_remote_match")
            return PublicationReceipt(
                operation_id=intent.operation_id,
                run_id=run_id,
                kind=kind,
                target_key=target_key,
                state="ambiguous",
                intended_commit_sha=snapshot.head_sha,
                reason="ambiguous remote matches; held for operator reconciliation",
            )

        # Recheck lease, generation, mode, and open base/head after paginated lookup immediately before POST.
        blocked_after = await self._verify_publish_preconditions(
            intent=intent,
            run_id=run_id,
            kind=kind,
            target_key=target_key,
            owner=owner,
            repo=repo,
            snapshot=snapshot,
            installation_token=installation_token,
            publication_mode=publication_mode,
            lease=lease,
            emergency_off_check=emergency_off_check,
        )
        if blocked_after is not None:
            return blocked_after

        await self.store.update_state(intent.operation_id, "publishing")
        try:
            if kind == "review":
                marked_review = review.model_copy(update={"event": guarded_event})
                remote_id = await self.github_client.post_review(
                    owner,
                    repo,
                    snapshot.scope.pr_number,
                    marked_review,
                    installation_token,
                    snapshot.head_sha,
                    operation_id=intent.operation_id,
                )
                remote_id_str = str(remote_id) if remote_id is not None else f"op:{intent.operation_id}"
            elif is_issue_comment_reply:
                body_with_marker = f"{operation_marker(intent.operation_id)}\n{reply_body or ''}"
                reply_id = await self.github_client.post_issue_comment(
                    owner,
                    repo,
                    snapshot.scope.pr_number,
                    body_with_marker,
                    installation_token,
                )
                remote_id_str = str(reply_id) if isinstance(reply_id, int) else f"issue-comment:{intent.operation_id}"
            else:
                body_with_marker = f"{operation_marker(intent.operation_id)}\n{reply_body or ''}"
                reply_id = await self.github_client.reply_to_review_comment(
                    owner,
                    repo,
                    snapshot.scope.pr_number,
                    in_reply_to,
                    body_with_marker,
                    installation_token,
                )
                remote_id_str = str(reply_id) if isinstance(reply_id, int) else f"reply:{intent.operation_id}"
        except Exception as exc:
            # Lost response reconciliation for review, issue-comment reply, and thread reply writes.
            try:
                match_status, found_id = await self._lookup_remote(
                    kind=kind,
                    target_key=target_key,
                    operation_id=intent.operation_id,
                    owner=owner,
                    repo=repo,
                    pr_number=snapshot.scope.pr_number,
                    installation_token=installation_token,
                    commit_id=snapshot.head_sha,
                    in_reply_to=in_reply_to,
                )
                if match_status == "matched":
                    await self.store.update_state(intent.operation_id, "published", remote_id=found_id)
                    return PublicationReceipt(
                        operation_id=intent.operation_id,
                        run_id=run_id,
                        kind=kind,
                        target_key=target_key,
                        state="published",
                        remote_id=found_id,
                        intended_commit_sha=snapshot.head_sha,
                        reconciled=True,
                        reason="reconciled remote operation after lost response",
                    )
            except Exception:
                pass
            await self.store.update_state(
                intent.operation_id,
                "ambiguous",
                error_code=type(exc).__name__.lower(),
            )
            self.logger.warning(
                "Publication outcome ambiguous op=%s run_id=%s error=%s",
                intent.operation_id,
                run_id,
                type(exc).__name__,
            )
            return PublicationReceipt(
                operation_id=intent.operation_id,
                run_id=run_id,
                kind=kind,
                target_key=target_key,
                state="ambiguous",
                intended_commit_sha=snapshot.head_sha,
                reason="lost response; held for reconciliation",
            )

        # Check for post-write head drift so an old result is never attributed to a newer commit.
        head_drift = False
        try:
            after_pr = await self.github_client.get_pull_request(
                owner, repo, snapshot.scope.pr_number, installation_token
            )
            head_drift = after_pr.head_sha != snapshot.head_sha
        except Exception:
            head_drift = False

        await self.store.update_state(
            intent.operation_id,
            "published",
            remote_id=remote_id_str,
            post_write_head_drift=head_drift,
        )
        return PublicationReceipt(
            operation_id=intent.operation_id,
            run_id=run_id,
            kind=kind,
            target_key=target_key,
            state="published",
            remote_id=remote_id_str,
            intended_commit_sha=snapshot.head_sha,
            post_write_head_drift=head_drift,
            reason="published",
        )
