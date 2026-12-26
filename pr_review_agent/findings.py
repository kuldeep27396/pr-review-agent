from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from pr_review_agent.models import Scope, Snapshot

FindingStatus = Literal["open", "still_present", "needs_verification", "resolved", "dismissed"]


def _normalize_token(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def make_fingerprint(
    category: str,
    canonical_symbol: str,
    root_cause: str,
    evidence_anchors: list[str],
) -> str:
    """Stable finding identity independent of display line numbers."""
    normalized_anchors = sorted({_normalize_token(a) for a in evidence_anchors if a.strip()})
    payload = {
        "category": _normalize_token(category),
        "canonical_symbol": _normalize_token(canonical_symbol),
        "root_cause": _normalize_token(root_cause),
        "evidence_anchors": normalized_anchors,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:32]


class ReuseCacheKey(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_digest: str
    dependency_digest: str = ""
    test_digest: str = ""
    base_sha: str
    policy_version: str
    prompt_version: str
    model_version: str
    tool_version: str


def can_reuse_task(previous: ReuseCacheKey | None, current: ReuseCacheKey) -> bool:
    if previous is None:
        return False
    return previous == current


class FindingCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: str
    severity: str
    canonical_symbol: str = ""
    root_cause: str
    primary_path: str
    display_line: int = Field(default=1, ge=1)
    evidence_anchors: list[str] = Field(default_factory=list)
    verified: bool = False
    message: str = ""


class TaskOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    path: str
    status: Literal["completed", "failed", "skipped"]
    candidates: list[FindingCandidate] = Field(default_factory=list)
    reused: bool = False


class StoredFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    finding_id: str
    installation_id: int
    repository_id: str
    pr_number: int
    fingerprint: str
    category: str
    severity: str
    canonical_symbol: str = ""
    root_cause: str
    primary_path: str
    display_line: int = 1
    evidence_anchors: list[str] = Field(default_factory=list)
    status: FindingStatus = "open"
    verified: bool = False
    first_seen_sha: str = ""
    last_seen_sha: str = ""
    resolved_sha: str | None = None
    resolution_evidence: str = ""
    dismissed_by: str | None = None
    dismissal_reason: str = ""
    thread_root_id: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class FindingEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    finding_id: str
    installation_id: int
    repository_id: str
    pr_number: int
    event_type: str
    actor: str = "system"
    reason: str = ""
    commit_sha: str = ""
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class Reconciliation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    findings: list[StoredFinding] = Field(default_factory=list)
    events: list[FindingEvent] = Field(default_factory=list)
    new_findings: list[StoredFinding] = Field(default_factory=list)
    carried_findings: list[StoredFinding] = Field(default_factory=list)
    resolved_findings: list[StoredFinding] = Field(default_factory=list)
    verification_requests: list[str] = Field(default_factory=list)
    suppress_inline_fingerprints: set[str] = Field(default_factory=set)
    carried_coverage_paths: set[str] = Field(default_factory=set)

    @property
    def has_carried_confirmed_blocker(self) -> bool:
        return any(
            f.status in {"open", "still_present"} and f.severity in {"high", "critical"} and f.verified
            for f in self.carried_findings
        )

    @property
    def has_uncertain_prior_blocker(self) -> bool:
        return any(
            f.status == "needs_verification" and f.severity in {"high", "critical"}
            for f in self.findings
        )

    @property
    def has_open_carried_high_unverified(self) -> bool:
        return any(
            f.status in {"open", "still_present"} and f.severity in {"high", "critical"} and not f.verified
            for f in self.carried_findings
        )

    @property
    def has_open_finding(self) -> bool:
        return any(f.status in {"open", "still_present", "needs_verification"} for f in self.findings)


def reconcile(
    previous: list[StoredFinding],
    results: list[TaskOutcome],
    snapshot: Snapshot,
    *,
    removed_paths: set[str] | None = None,
    renamed_map: dict[str, str] | None = None,
    resolved_fingerprints: set[str] | None = None,
    resolution_details: dict[str, dict[str, Any]] | None = None,
) -> Reconciliation:
    """Reconcile prior PR findings with new task outcomes across commits."""
    now = datetime.now(timezone.utc)
    removed = removed_paths or set()
    renames = renamed_map or {}
    explicitly_resolved = resolved_fingerprints or set()
    res_details = resolution_details or {}
    reverse_renames = {new_p: old_p for old_p, new_p in renames.items()}
    scope = snapshot.scope
    repo_id = str(scope.repository_id)

    completed_paths = {r.path for r in results if r.status == "completed"}
    failed_paths = {r.path for r in results if r.status == "failed"}
    reused_paths = {r.path for r in results if r.status == "completed" and r.reused}

    # Index candidates from completed tasks by fingerprint.
    seen_candidates: dict[str, FindingCandidate] = {}
    for res in results:
        if res.status != "completed":
            continue
        for cand in res.candidates:
            fp = make_fingerprint(cand.category, cand.canonical_symbol, cand.root_cause, cand.evidence_anchors or [cand.primary_path])
            if fp not in seen_candidates:
                seen_candidates[fp] = cand

    prev_by_fp: dict[str, StoredFinding] = {f.fingerprint: f.model_copy(deep=True) for f in previous}
    updated_findings: list[StoredFinding] = []
    events: list[FindingEvent] = []
    new_findings: list[StoredFinding] = []
    carried_findings: list[StoredFinding] = []
    resolved_findings: list[StoredFinding] = []
    verification_requests: list[str] = []
    suppress_inline: set[str] = set()
    matched_prev_fps: set[str] = set()

    def _emit(finding: StoredFinding, event_type: str, reason: str, details: dict[str, Any] | None = None) -> None:
        events.append(
            FindingEvent(
                finding_id=finding.finding_id,
                installation_id=scope.installation_id,
                repository_id=repo_id,
                pr_number=scope.pr_number,
                event_type=event_type,
                actor="system",
                reason=reason,
                commit_sha=snapshot.head_sha,
                details=details or {},
                created_at=now,
            )
        )

    for fp, cand in seen_candidates.items():
        if fp in prev_by_fp:
            matched_prev_fps.add(fp)
            existing = prev_by_fp[fp]
            existing.display_line = cand.display_line
            existing.last_seen_sha = snapshot.head_sha
            existing.primary_path = cand.primary_path
            existing.verified = existing.verified or cand.verified
            existing.updated_at = now
            if existing.status == "dismissed":
                updated_findings.append(existing)
                continue
            existing.status = "still_present"
            suppress_inline.add(fp)
            updated_findings.append(existing)
            carried_findings.append(existing)
            _emit(existing, "still_present", "re-observed in current snapshot")
            continue

        # Check for ambiguous match against an unmatched prior finding in the same path/category.
        ambiguous_target = None
        for pfp, prev in prev_by_fp.items():
            if pfp in matched_prev_fps or prev.status in {"resolved", "dismissed"}:
                continue
            same_file = prev.primary_path == cand.primary_path or renames.get(prev.primary_path) == cand.primary_path
            if same_file and _normalize_token(prev.category) == _normalize_token(cand.category) and prev.canonical_symbol and _normalize_token(prev.canonical_symbol) == _normalize_token(cand.canonical_symbol):
                ambiguous_target = prev
                break

        if ambiguous_target is not None:
            matched_prev_fps.add(ambiguous_target.fingerprint)
            ambiguous_target.status = "needs_verification"
            ambiguous_target.last_seen_sha = snapshot.head_sha
            ambiguous_target.display_line = cand.display_line
            ambiguous_target.updated_at = now
            updated_findings.append(ambiguous_target)
            verification_requests.append(ambiguous_target.finding_id)
            _emit(ambiguous_target, "needs_verification", "ambiguous match to updated finding")
            continue

        created = StoredFinding(
            finding_id=uuid.uuid4().hex,
            installation_id=scope.installation_id,
            repository_id=repo_id,
            pr_number=scope.pr_number,
            fingerprint=fp,
            category=cand.category,
            severity=cand.severity,
            canonical_symbol=cand.canonical_symbol,
            root_cause=cand.root_cause,
            primary_path=cand.primary_path,
            display_line=cand.display_line,
            evidence_anchors=cand.evidence_anchors or [cand.primary_path],
            status="open",
            verified=cand.verified,
            first_seen_sha=snapshot.head_sha,
            last_seen_sha=snapshot.head_sha,
            created_at=now,
            updated_at=now,
        )
        updated_findings.append(created)
        new_findings.append(created)
        _emit(created, "opened", "new finding detected")

    # Handle unmatched prior findings.
    for fp, prev in prev_by_fp.items():
        if fp in matched_prev_fps:
            continue
        if prev.status in {"resolved", "dismissed"}:
            updated_findings.append(prev)
            continue

        current_path = renames.get(prev.primary_path, prev.primary_path)
        prev_was_renamed = current_path != prev.primary_path
        if prev_was_renamed:
            prev.primary_path = current_path

        if prev.primary_path in removed or reverse_renames.get(prev.primary_path) in removed:
            prev.status = "resolved"
            prev.resolved_sha = snapshot.head_sha
            prev.resolution_evidence = "verified_removal"
            prev.updated_at = now
            updated_findings.append(prev)
            resolved_findings.append(prev)
            _emit(prev, "resolved", "affected file removed")
            continue

        if current_path in failed_paths:
            prev.status = "needs_verification"
            prev.updated_at = now
            updated_findings.append(prev)
            verification_requests.append(prev.finding_id)
            _emit(prev, "needs_verification", "analysis failed on affected file")
            continue

        if current_path in completed_paths:
            if fp in explicitly_resolved:
                prev.status = "resolved"
                prev.resolved_sha = snapshot.head_sha
                prev.resolution_evidence = "checked_current_implementation"
                prev.updated_at = now
                updated_findings.append(prev)
                resolved_findings.append(prev)
                _emit(prev, "resolved", "explicitly verified resolved in current implementation", details=res_details.get(fp))
                continue
            # Never close a prior finding purely from omission on a completed task.
            prev.status = "needs_verification"
            prev.updated_at = now
            suppress_inline.add(fp)
            updated_findings.append(prev)
            carried_findings.append(prev)
            verification_requests.append(prev.finding_id)
            _emit(prev, "needs_verification", "prior finding omitted without explicit fix evidence")
            continue

        # Preserve needs_verification across unrelated pushes without fabricating a new observation.
        if prev.status == "needs_verification":
            suppress_inline.add(fp)
            updated_findings.append(prev)
            carried_findings.append(prev)
            verification_requests.append(prev.finding_id)
            continue

        # Unrelated change (e.g., R06 commit B modified b.py while defect is in a.py):
        # keep finding open/still_present without repeating inline comment.
        prev.status = "still_present"
        prev.updated_at = now
        suppress_inline.add(fp)
        updated_findings.append(prev)
        carried_findings.append(prev)
        _emit(prev, "still_present", "affected file unchanged in this revision")

    return Reconciliation(
        findings=updated_findings,
        events=events,
        new_findings=new_findings,
        carried_findings=carried_findings,
        resolved_findings=resolved_findings,
        verification_requests=verification_requests,
        suppress_inline_fingerprints=suppress_inline,
        carried_coverage_paths=reused_paths,
    )


class FindingStore(Protocol):
    async def list_findings(self, scope: Scope) -> list[StoredFinding]: ...
    async def save_reconciliation(self, scope: Scope, reconciliation: Reconciliation) -> None: ...
    async def dismiss_finding(self, scope: Scope, finding_id: str, actor: str, reason: str) -> StoredFinding | None: ...
    async def list_events(self, scope: Scope, finding_id: str) -> list[FindingEvent]: ...


class InMemoryFindingStore:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._findings: dict[tuple[int, str, int], dict[str, StoredFinding]] = {}
        self._events: dict[tuple[int, str, int, str], list[FindingEvent]] = {}

    @staticmethod
    def _skey(scope: Scope) -> tuple[int, str, int]:
        return (scope.installation_id, str(scope.repository_id), scope.pr_number)

    async def list_findings(self, scope: Scope) -> list[StoredFinding]:
        async with self._lock:
            bucket = self._findings.get(self._skey(scope), {})
            return [f.model_copy(deep=True) for f in bucket.values()]

    async def save_reconciliation(self, scope: Scope, reconciliation: Reconciliation) -> None:
        async with self._lock:
            skey = self._skey(scope)
            bucket = self._findings.setdefault(skey, {})
            for finding in reconciliation.findings:
                bucket[finding.fingerprint] = finding.model_copy(deep=True)
            for evt in reconciliation.events:
                ekey = (*skey, evt.finding_id)
                self._events.setdefault(ekey, []).append(evt.model_copy(deep=True))

    async def dismiss_finding(self, scope: Scope, finding_id: str, actor: str, reason: str) -> StoredFinding | None:
        async with self._lock:
            skey = self._skey(scope)
            bucket = self._findings.get(skey, {})
            for finding in bucket.values():
                if finding.finding_id == finding_id:
                    finding.status = "dismissed"
                    finding.dismissed_by = actor
                    finding.dismissal_reason = reason
                    finding.updated_at = datetime.now(timezone.utc)
                    ekey = (*skey, finding_id)
                    self._events.setdefault(ekey, []).append(
                        FindingEvent(
                            finding_id=finding_id,
                            installation_id=scope.installation_id,
                            repository_id=str(scope.repository_id),
                            pr_number=scope.pr_number,
                            event_type="dismissed",
                            actor=actor,
                            reason=reason,
                        )
                    )
                    return finding.model_copy(deep=True)
            return None

    async def list_events(self, scope: Scope, finding_id: str) -> list[FindingEvent]:
        async with self._lock:
            skey = self._skey(scope)
            return [e.model_copy(deep=True) for e in self._events.get((*skey, finding_id), [])]


class PostgresFindingStore:
    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def list_findings(self, scope: Scope) -> list[StoredFinding]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT finding_id, installation_id, repository_id, pr_number, fingerprint,
                       category, severity, canonical_symbol, root_cause, primary_path,
                       display_line, evidence_anchors, status, verified, first_seen_sha,
                       last_seen_sha, resolved_sha, resolution_evidence, dismissed_by,
                       dismissal_reason, thread_root_id, created_at, updated_at
                FROM findings
                WHERE installation_id = %s AND repository_id = %s AND pr_number = %s
                """,
                (scope.installation_id, str(scope.repository_id), scope.pr_number),
            )
            rows = await cur.fetchall()
            out: list[StoredFinding] = []
            for row in rows:
                anchors = row[11] if isinstance(row[11], list) else json.loads(row[11] or "[]")
                out.append(
                    StoredFinding(
                        finding_id=row[0],
                        installation_id=row[1],
                        repository_id=row[2],
                        pr_number=row[3],
                        fingerprint=row[4],
                        category=row[5],
                        severity=row[6],
                        canonical_symbol=row[7],
                        root_cause=row[8],
                        primary_path=row[9],
                        display_line=row[10],
                        evidence_anchors=anchors,
                        status=row[12],
                        verified=bool(row[13]),
                        first_seen_sha=row[14],
                        last_seen_sha=row[15],
                        resolved_sha=row[16],
                        resolution_evidence=row[17],
                        dismissed_by=row[18],
                        dismissal_reason=row[19],
                        thread_root_id=row[20],
                        created_at=row[21],
                        updated_at=row[22],
                    )
                )
            return out

    async def save_reconciliation(self, scope: Scope, reconciliation: Reconciliation) -> None:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                for f in reconciliation.findings:
                    await conn.execute(
                        """
                        INSERT INTO findings (
                            finding_id, installation_id, repository_id, pr_number, fingerprint,
                            category, severity, canonical_symbol, root_cause, primary_path,
                            display_line, evidence_anchors, status, verified, first_seen_sha,
                            last_seen_sha, resolved_sha, resolution_evidence, dismissed_by,
                            dismissal_reason, thread_root_id, created_at, updated_at
                        )
                        VALUES (
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb,
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                        )
                        ON CONFLICT (installation_id, repository_id, pr_number, fingerprint)
                        DO UPDATE SET
                            primary_path = EXCLUDED.primary_path,
                            display_line = EXCLUDED.display_line,
                            status = EXCLUDED.status,
                            verified = EXCLUDED.verified,
                            last_seen_sha = EXCLUDED.last_seen_sha,
                            resolved_sha = EXCLUDED.resolved_sha,
                            resolution_evidence = EXCLUDED.resolution_evidence,
                            dismissed_by = EXCLUDED.dismissed_by,
                            dismissal_reason = EXCLUDED.dismissal_reason,
                            updated_at = EXCLUDED.updated_at
                        """,
                        (
                            f.finding_id,
                            f.installation_id,
                            f.repository_id,
                            f.pr_number,
                            f.fingerprint,
                            f.category,
                            f.severity,
                            f.canonical_symbol,
                            f.root_cause,
                            f.primary_path,
                            f.display_line,
                            json.dumps(f.evidence_anchors),
                            f.status,
                            f.verified,
                            f.first_seen_sha,
                            f.last_seen_sha,
                            f.resolved_sha,
                            f.resolution_evidence,
                            f.dismissed_by,
                            f.dismissal_reason,
                            f.thread_root_id,
                            f.created_at,
                            f.updated_at,
                        ),
                    )
                for evt in reconciliation.events:
                    await conn.execute(
                        """
                        INSERT INTO finding_events (
                            event_id, finding_id, installation_id, repository_id, pr_number,
                            event_type, actor, reason, commit_sha, details, created_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                        ON CONFLICT (event_id) DO NOTHING
                        """,
                        (
                            evt.event_id,
                            evt.finding_id,
                            evt.installation_id,
                            evt.repository_id,
                            evt.pr_number,
                            evt.event_type,
                            evt.actor,
                            evt.reason,
                            evt.commit_sha,
                            json.dumps(evt.details),
                            evt.created_at,
                        ),
                    )

    async def dismiss_finding(self, scope: Scope, finding_id: str, actor: str, reason: str) -> StoredFinding | None:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    """
                    UPDATE findings
                    SET status = 'dismissed',
                        dismissed_by = %s,
                        dismissal_reason = %s,
                        updated_at = NOW()
                    WHERE installation_id = %s AND repository_id = %s AND pr_number = %s AND finding_id = %s
                    RETURNING finding_id, installation_id, repository_id, pr_number, fingerprint,
                              category, severity, canonical_symbol, root_cause, primary_path,
                              display_line, evidence_anchors, status, verified, first_seen_sha,
                              last_seen_sha, resolved_sha, resolution_evidence, dismissed_by,
                              dismissal_reason, thread_root_id, created_at, updated_at
                    """,
                    (actor, reason, scope.installation_id, str(scope.repository_id), scope.pr_number, finding_id),
                )
                row = await cur.fetchone()
                if row is None:
                    return None
                await conn.execute(
                    """
                    INSERT INTO finding_events (
                        event_id, finding_id, installation_id, repository_id, pr_number,
                        event_type, actor, reason, commit_sha, details
                    )
                    VALUES (%s, %s, %s, %s, %s, 'dismissed', %s, %s, '', '{}'::jsonb)
                    """,
                    (uuid.uuid4().hex, finding_id, scope.installation_id, str(scope.repository_id), scope.pr_number, actor, reason),
                )
                anchors = row[11] if isinstance(row[11], list) else json.loads(row[11] or "[]")
                return StoredFinding(
                    finding_id=row[0],
                    installation_id=row[1],
                    repository_id=row[2],
                    pr_number=row[3],
                    fingerprint=row[4],
                    category=row[5],
                    severity=row[6],
                    canonical_symbol=row[7],
                    root_cause=row[8],
                    primary_path=row[9],
                    display_line=row[10],
                    evidence_anchors=anchors,
                    status=row[12],
                    verified=bool(row[13]),
                    first_seen_sha=row[14],
                    last_seen_sha=row[15],
                    resolved_sha=row[16],
                    resolution_evidence=row[17],
                    dismissed_by=row[18],
                    dismissal_reason=row[19],
                    thread_root_id=row[20],
                    created_at=row[21],
                    updated_at=row[22],
                )

    async def list_events(self, scope: Scope, finding_id: str) -> list[FindingEvent]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT event_id, finding_id, installation_id, repository_id, pr_number,
                       event_type, actor, reason, commit_sha, details, created_at
                FROM finding_events
                WHERE installation_id = %s AND repository_id = %s AND pr_number = %s AND finding_id = %s
                ORDER BY created_at ASC
                """,
                (scope.installation_id, str(scope.repository_id), scope.pr_number, finding_id),
            )
            rows = await cur.fetchall()
            out: list[FindingEvent] = []
            for row in rows:
                details = row[9] if isinstance(row[9], dict) else json.loads(row[9] or "{}")
                out.append(
                    FindingEvent(
                        event_id=row[0],
                        finding_id=row[1],
                        installation_id=row[2],
                        repository_id=row[3],
                        pr_number=row[4],
                        event_type=row[5],
                        actor=row[6],
                        reason=row[7],
                        commit_sha=row[8],
                        details=details,
                        created_at=row[10],
                    )
                )
            return out
