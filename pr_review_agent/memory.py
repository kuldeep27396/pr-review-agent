from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from pr_review_agent.diff import matches_glob
from pr_review_agent.models import Scope, Snapshot

MemoryTier = Literal["organization", "repository"]
FeedbackReason = Literal["confirmed", "false_positive", "intentional", "duplicate", "out_of_scope", "incorrect_fix"]


class Actor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    login: str
    authorized: bool = False
    association: str = "NONE"


class MemoryEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entry_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    installation_id: int
    repository_id: str | None = None
    tier: MemoryTier
    path_glob: str = "**"
    rule_key: str
    content: str
    provenance: str
    approved_by: str | None = None
    evidence_digest: str = ""
    version: int = 1
    active: bool = True
    last_verified_at: datetime | None = None
    expires_at: datetime | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class FeedbackReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feedback_id: str
    finding_id: str
    installation_id: int
    repository_id: str
    pr_number: int
    actor_login: str
    reason: FeedbackReason
    applied_to_policy: bool = False
    weak_signal: bool = False
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class MemoryStore(Protocol):
    async def add_entry(self, entry: MemoryEntry) -> MemoryEntry: ...
    async def delete_entry(self, installation_id: int, entry_id: str) -> bool: ...
    async def delete_installation(self, installation_id: int) -> int: ...
    async def retrieve(
        self,
        scope: Scope,
        paths: list[str],
        as_of: Snapshot,
        *,
        doc_digests: dict[str, str] | None = None,
        max_tokens: int = 1000,
    ) -> list[MemoryEntry]: ...
    async def record_feedback(
        self,
        scope: Scope,
        finding_id: str,
        actor: Actor,
        reason: FeedbackReason,
        *,
        note: str = "",
        weak_signal: bool = False,
    ) -> FeedbackReceipt: ...


class InMemoryMemoryStore:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._entries: dict[str, MemoryEntry] = {}
        self._feedback: list[FeedbackReceipt] = []

    async def add_entry(self, entry: MemoryEntry) -> MemoryEntry:
        # Unapproved entries cannot become authoritative rules.
        if not entry.approved_by:
            raise ValueError("MemoryEntry requires approved_by identity to be stored as authoritative")
        async with self._lock:
            stored = entry.model_copy(deep=True)
            self._entries[stored.entry_id] = stored
            return stored.model_copy(deep=True)

    async def delete_entry(self, installation_id: int, entry_id: str) -> bool:
        async with self._lock:
            entry = self._entries.get(entry_id)
            if not entry or entry.installation_id != installation_id:
                return False
            del self._entries[entry_id]
            return True

    async def delete_installation(self, installation_id: int) -> int:
        async with self._lock:
            to_remove = [eid for eid, e in self._entries.items() if e.installation_id == installation_id]
            for eid in to_remove:
                del self._entries[eid]
            self._feedback = [fb for fb in self._feedback if fb.installation_id != installation_id]
            return len(to_remove)

    async def retrieve(
        self,
        scope: Scope,
        paths: list[str],
        as_of: Snapshot,
        *,
        doc_digests: dict[str, str] | None = None,
        max_tokens: int = 1000,
    ) -> list[MemoryEntry]:
        now = datetime.now(timezone.utc)
        digests = doc_digests or {}
        repo_id = str(scope.repository_id)
        async with self._lock:
            candidates: list[MemoryEntry] = []
            for entry in self._entries.values():
                if not entry.active or not entry.approved_by:
                    continue
                if entry.installation_id != scope.installation_id:
                    continue
                if entry.tier == "repository" and entry.repository_id != repo_id:
                    continue
                if entry.expires_at is not None and entry.expires_at <= now:
                    continue
                # Invalidate if supporting document digest changed.
                if entry.evidence_digest and entry.provenance in digests:
                    if digests[entry.provenance] != entry.evidence_digest:
                        continue
                if paths and not any(matches_glob(p, entry.path_glob) for p in paths):
                    continue
                candidates.append(entry.model_copy(deep=True))

        # Precedence: organization rules override conflicting lower-priority repository rules on the same rule_key.
        candidates.sort(key=lambda e: (0 if e.tier == "organization" else 1, -e.version, e.entry_id))
        selected: list[MemoryEntry] = []
        seen_rule_keys: set[str] = set()
        used_tokens = 0
        for entry in candidates:
            if entry.rule_key in seen_rule_keys:
                continue
            token_cost = max(1, len(entry.content) // 4)
            if used_tokens + token_cost > max_tokens:
                continue
            seen_rule_keys.add(entry.rule_key)
            selected.append(entry)
            used_tokens += token_cost
        return selected

    async def record_feedback(
        self,
        scope: Scope,
        finding_id: str,
        actor: Actor,
        reason: FeedbackReason,
        *,
        note: str = "",
        weak_signal: bool = False,
    ) -> FeedbackReceipt:
        receipt = FeedbackReceipt(
            feedback_id=uuid.uuid4().hex,
            finding_id=finding_id,
            installation_id=scope.installation_id,
            repository_id=str(scope.repository_id),
            pr_number=scope.pr_number,
            actor_login=actor.login,
            reason=reason,
            applied_to_policy=False,  # Feedback never silently mutates policy rules.
            weak_signal=weak_signal,
        )
        async with self._lock:
            self._feedback.append(receipt)
        return receipt
