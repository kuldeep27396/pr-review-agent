from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_ai.capabilities.hooks import Hooks
from pydantic_ai.exceptions import UsageLimitExceeded

from pr_review_agent.models import Scope, Snapshot

TaskRole = Literal["functional", "cross_file", "testing", "verifier"]
TaskFailureReason = Literal[
    "",
    "model_refusal",
    "unavailable_source",
    "schema_failure",
    "rate_limit",
    "deadline",
    "budget_exhausted",
    "provider_error",
    "invalid_evidence",
]


def sha256_digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]


class EvidenceRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repository_id: str
    commit_sha: str
    path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    quote: str = ""
    content_digest: str = ""

    @field_validator("end_line")
    @classmethod
    def _validate_range(cls, value: int, info: Any) -> int:
        start = info.data.get("start_line")
        if start is not None and value < start:
            raise ValueError("end_line must be >= start_line")
        return value


class FindingCandidateV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: Literal["bug", "security", "performance", "maintainability", "best-practice", "test-gap", "compatibility", "concurrency"]
    severity: Literal["critical", "high", "medium", "low"]
    affected_symbol: str = ""
    primary_location: str
    evidence_refs: list[EvidenceRef] = Field(min_length=1)
    trigger: str = ""
    expected: str = ""
    actual: str = ""
    impact: str = ""
    attribution: Literal["introduced", "modified", "pre_existing", "unknown"] = "introduced"
    suggested_fix: str = ""
    regression_test: str = ""

    @field_validator("primary_location")
    @classmethod
    def _nonblank_location(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("primary_location must be nonblank")
        return stripped


class AgentReviewOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str
    candidates: list[FindingCandidateV2] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    refused: bool = False

    @field_validator("summary")
    @classmethod
    def _nonblank_summary(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("summary must be nonblank")
        return stripped


class UsageRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    tool_calls: int = 0
    estimated_cost_usd: float | None = None


class ReviewTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    run_id: str
    role: TaskRole = "functional"
    path: str
    changed_symbols: list[str] = Field(default_factory=list)
    hunk_ids: list[str] = Field(default_factory=list)
    required: bool = True
    budget_requests: int = Field(default=3, ge=1)
    repository_id: str = ""
    commit_sha: str = ""
    patch: str = ""
    source_excerpt: str = ""
    base_excerpt: str = ""
    context_notes: str = ""


class TaskResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    status: Literal["completed", "failed", "skipped"]
    covered_hunk_ids: list[str] = Field(default_factory=list)
    candidates: list[FindingCandidateV2] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    reason: TaskFailureReason = ""
    usage: UsageRecord = Field(default_factory=UsageRecord)


class SharedRunBudget:
    """Thread/task-safe shared budget enforced before parallel model/tool requests."""

    def __init__(
        self,
        *,
        max_model_attempts: int = 8,
        max_tool_attempts: int = 20,
        reserved_for_verification: int = 0,
    ) -> None:
        self._lock = asyncio.Lock()
        self.max_model_attempts = max_model_attempts
        self.max_tool_attempts = max_tool_attempts
        self.reserved_for_verification = reserved_for_verification
        self.reserved_requests = 0
        self.reserved_tool_calls = 0
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.total_cost_usd: float | None = None
        self._unknown_cost_seen = False

    async def reserve_request(self, count: int = 1, *, is_verification: bool = False) -> bool:
        async with self._lock:
            ceiling = self.max_model_attempts if is_verification else max(0, self.max_model_attempts - self.reserved_for_verification)
            if self.reserved_requests + count > ceiling:
                return False
            self.reserved_requests += count
            return True

    async def reserve_tool_call(self, count: int = 1) -> bool:
        async with self._lock:
            if self.reserved_tool_calls + count > self.max_tool_attempts:
                return False
            self.reserved_tool_calls += count
            return True

    async def record_usage(
        self,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float | None = None,
    ) -> None:
        async with self._lock:
            self.total_input_tokens += input_tokens
            self.total_output_tokens += output_tokens
            if cost_usd is None:
                self._unknown_cost_seen = True
                self.total_cost_usd = None
            elif not self._unknown_cost_seen:
                self.total_cost_usd = (self.total_cost_usd or 0.0) + cost_usd


SourceReader = Callable[[str, str], Awaitable[str | None]]


@dataclass
class ReviewDeps:
    scope: Scope
    snapshot: Snapshot
    budget: SharedRunBudget
    allowed_providers: tuple[str, ...] = ("groq", "openai")
    pinned_sources: dict[tuple[str, str], str] = field(default_factory=dict)
    source_reader: SourceReader | None = None
    trace_events: list[dict[str, Any]] = field(default_factory=list)
    max_local_requests: int = 3
    deadline_seconds: float = 30.0
    is_verification: bool = False

    def record_trace(self, stage: str, **fields: Any) -> None:
        # Keep raw prompts, credentials, and source code out of trace records.
        safe = {k: v for k, v in fields.items() if k not in {"prompt", "source", "content", "token", "api_key"}}
        self.trace_events.append({"stage": stage, **safe})

    async def read_source(self, commit_sha: str, path: str) -> str | None:
        key = (commit_sha, path)
        if key in self.pinned_sources:
            return self.pinned_sources[key]
        if self.source_reader is not None:
            return await self.source_reader(commit_sha, path)
        return None


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def validate_evidence_ref(ref: EvidenceRef, source_text: str | None) -> tuple[bool, str]:
    if source_text is None:
        return False, f"unavailable source for {ref.path}@{ref.commit_sha}"
    lines = source_text.splitlines()
    if ref.start_line < 1 or ref.end_line > len(lines):
        return False, f"line range {ref.start_line}-{ref.end_line} out of bounds for {ref.path} ({len(lines)} lines)"
    if ref.content_digest:
        actual_digest = sha256_digest(source_text)
        if ref.content_digest != actual_digest:
            return False, f"content digest mismatch for {ref.path}"
    if ref.quote:
        sliced = "\n".join(lines[ref.start_line - 1 : ref.end_line])
        if _normalize_ws(ref.quote) not in _normalize_ws(sliced):
            return False, f"quote not found in {ref.path}:{ref.start_line}-{ref.end_line}"
    return True, ""


def build_telemetry_hooks(deps: ReviewDeps) -> Hooks:
    hooks = Hooks()

    @hooks.on.before_model_request
    async def _before_request(ctx: Any, request_context: Any) -> Any:
        allowed = await deps.budget.reserve_request(1, is_verification=deps.is_verification)
        if not allowed:
            deps.record_trace("budget_exhausted", role="agent")
            raise UsageLimitExceeded("shared run model attempt budget exhausted")
        deps.record_trace("model_request_started", message_count=len(getattr(request_context, "messages", [])))
        return request_context

    return hooks
