from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from pr_review_agent.config import Settings, parse_repo_config

CoverageStatus = Literal["complete", "partial", "none"]
Recommendation = Literal["incomplete", "no_findings", "attention", "blocked", "skipped"]
PublicationMode = Literal["off", "shadow", "advisory"]
GitHubReviewEvent = Literal["APPROVE", "COMMENT", "REQUEST_CHANGES"]

_PUBLICATION_RANK: dict[str, int] = {"off": 0, "shadow": 1, "advisory": 2, "blocking": 3, "approval": 4}
_TIGHTENABLE_CAPS = (
    "max_files_to_review",
    "max_comments_per_review",
    "max_patch_chars",
    "max_file_context_chars",
    "request_parallelism",
)


class EffectivePolicy(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    scope_key: str
    base_sha: str
    policy_version: str
    settings: Settings
    allow_blocking: bool = False
    allow_auto_approve: bool = False
    source_layers: list[str] = Field(default_factory=list)


def resolve_policy(
    scope: Any,
    base_sha: str,
    service_settings: Settings,
    *,
    repo_config_text: str | None = None,
    org_overrides: dict[str, Any] | None = None,
    command_options: dict[str, Any] | None = None,
) -> EffectivePolicy:
    """Resolve effective policy strictly from trusted base revision with hard service ceilings."""
    layers: list[str] = ["service"]
    effective = service_settings

    def _apply_layer(name: str, raw: dict[str, Any] | None) -> None:
        nonlocal effective
        if not raw:
            return
        safe_overrides = dict(raw)
        # Never allow any lower layer to raise publication_mode above the service limit.
        safe_overrides.pop("publication_mode", None)
        for cap_key in _TIGHTENABLE_CAPS:
            if cap_key in safe_overrides and safe_overrides[cap_key] is not None:
                try:
                    requested = int(safe_overrides[cap_key])
                except (TypeError, ValueError):
                    safe_overrides.pop(cap_key, None)
                    continue
                service_cap = getattr(service_settings, cap_key)
                safe_overrides[cap_key] = min(service_cap, max(0 if cap_key == "max_comments_per_review" else 1, requested))
        effective = effective.with_overrides(safe_overrides)
        layers.append(name)

    _apply_layer("org", org_overrides)
    if repo_config_text:
        try:
            _apply_layer("repo_base", parse_repo_config(repo_config_text))
        except Exception:
            layers.append("repo_base_invalid")
    _apply_layer("command", command_options)

    fingerprint_data = {
        "base_sha": base_sha,
        "layers": layers,
        "publication_mode": effective.publication_mode,
        "max_files_to_review": effective.max_files_to_review,
        "max_comments_per_review": effective.max_comments_per_review,
        "include_patterns": list(effective.include_patterns),
        "exclude_patterns": list(effective.exclude_patterns),
        "review_simple_changes": effective.review_simple_changes,
        "enable_incremental_reviews": effective.enable_incremental_reviews,
        "enable_test_plan": effective.enable_test_plan,
        "enable_conversation": effective.enable_conversation,
    }
    policy_version = hashlib.sha256(
        json.dumps(fingerprint_data, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]

    scope_key = (
        f"{scope.installation_id}:{scope.repository_id}:{scope.pr_number}"
        if hasattr(scope, "installation_id")
        else str(scope)
    )
    return EffectivePolicy(
        scope_key=scope_key,
        base_sha=base_sha,
        policy_version=policy_version,
        settings=effective,
        allow_blocking=False,
        allow_auto_approve=False,
        source_layers=layers,
    )


class ReviewFacts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    eligible_count: int = Field(default=0, ge=0)
    completed_count: int = Field(default=0, ge=0)
    failed_count: int = Field(default=0, ge=0)
    skipped_required_count: int = Field(default=0, ge=0)
    excluded_count: int = Field(default=0, ge=0)
    missing_source_count: int = Field(default=0, ge=0)
    budget_exhausted: bool = False
    uncertain_prior_blocker: bool = False
    coverage_override: CoverageStatus | None = None
    has_verified_blocking_finding: bool = False
    has_carried_confirmed_blocker: bool = False
    has_open_finding: bool = False
    open_high_or_critical_unverified: bool = False
    publication_mode: PublicationMode = "advisory"
    is_current_head: bool = True
    is_pr_open: bool = True
    superseded: bool = False
    cancelled: bool = False
    trusted_explicit_exclusion: bool = False
    post_review_summary: bool = True
    allow_blocking: bool = False
    allow_auto_approve: bool = False


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    coverage: CoverageStatus
    recommendation: Recommendation
    github_event: GitHubReviewEvent | None = None
    reasons: list[str] = Field(default_factory=list)

    @property
    def should_publish(self) -> bool:
        return self.github_event is not None


def compute_coverage(facts: ReviewFacts) -> CoverageStatus:
    if facts.coverage_override is not None:
        return facts.coverage_override
    if facts.eligible_count == 0 or facts.completed_count == 0:
        return "none"
    if (
        facts.completed_count < facts.eligible_count
        or facts.failed_count > 0
        or facts.skipped_required_count > 0
        or facts.missing_source_count > 0
        or facts.budget_exhausted
    ):
        return "partial"
    return "complete"


def enforce_publication_mode(
    event: GitHubReviewEvent | None,
    mode: PublicationMode,
    *,
    allow_blocking: bool = False,
    allow_auto_approve: bool = False,
) -> GitHubReviewEvent | None:
    if event is None or mode in ("off", "shadow"):
        return None
    if mode == "advisory":
        return "COMMENT"
    if event == "REQUEST_CHANGES" and not allow_blocking:
        return "COMMENT"
    if event == "APPROVE" and not allow_auto_approve:
        return "COMMENT"
    return event


def _determine_recommendation(facts: ReviewFacts, coverage: CoverageStatus) -> tuple[Recommendation, list[str]]:
    reasons: list[str] = []

    if facts.trusted_explicit_exclusion and facts.eligible_count == 0:
        return "skipped", ["explicit trusted exclusion with zero eligible changes"]

    incomplete_reasons: list[str] = []
    if facts.eligible_count == 0:
        incomplete_reasons.append("no eligible changes analyzed")
    if facts.failed_count > 0:
        incomplete_reasons.append(f"{facts.failed_count} required task(s) failed")
    if facts.skipped_required_count > 0:
        incomplete_reasons.append(f"{facts.skipped_required_count} required task(s) skipped")
    if facts.missing_source_count > 0:
        incomplete_reasons.append(f"{facts.missing_source_count} source file(s) unavailable")
    if facts.budget_exhausted:
        incomplete_reasons.append("review budget exhausted")
    if facts.uncertain_prior_blocker:
        incomplete_reasons.append("prior blocking finding requires verification")
    if coverage != "complete" and not incomplete_reasons:
        incomplete_reasons.append(f"review coverage is {coverage}")

    if incomplete_reasons:
        if facts.has_verified_blocking_finding or facts.has_carried_confirmed_blocker:
            incomplete_reasons.append("known blocking finding(s) preserved")
        return "incomplete", incomplete_reasons

    if facts.has_verified_blocking_finding or facts.has_carried_confirmed_blocker:
        if facts.has_verified_blocking_finding:
            reasons.append("verified high/critical regression detected")
        if facts.has_carried_confirmed_blocker:
            reasons.append("carried confirmed blocker remains open")
        return "blocked", reasons

    if facts.has_open_finding or facts.open_high_or_critical_unverified:
        if facts.open_high_or_critical_unverified:
            reasons.append("unverified high/critical finding(s) remain open")
        if facts.has_open_finding:
            reasons.append("nonblocking or unverified finding(s) remain open")
        return "attention", reasons

    return "no_findings", ["complete review found no remaining issues"]


def decide(facts: ReviewFacts) -> Decision:
    coverage = compute_coverage(facts)
    recommendation, reasons = _determine_recommendation(facts, coverage)

    suppress_reasons: list[str] = []
    if facts.superseded:
        suppress_reasons.append("run superseded")
    if facts.cancelled:
        suppress_reasons.append("run cancelled")
    if not facts.is_pr_open:
        suppress_reasons.append("pull request is closed")
    if not facts.is_current_head:
        suppress_reasons.append("snapshot does not match current head")
    if facts.publication_mode in ("off", "shadow"):
        suppress_reasons.append(f"publication suppressed: {facts.publication_mode} mode")

    if suppress_reasons:
        return Decision(
            coverage=coverage,
            recommendation=recommendation,
            github_event=None,
            reasons=suppress_reasons + reasons,
        )

    if recommendation == "skipped":
        event: GitHubReviewEvent | None = None
    elif recommendation == "incomplete":
        event = "COMMENT"
    elif recommendation == "blocked":
        event = "REQUEST_CHANGES" if facts.allow_blocking else "COMMENT"
    elif recommendation == "attention":
        event = "COMMENT"
    else:
        if facts.allow_auto_approve:
            event = "APPROVE"
        elif facts.post_review_summary:
            event = "COMMENT"
        else:
            event = None

    guarded_event = enforce_publication_mode(
        event,
        facts.publication_mode,
        allow_blocking=facts.allow_blocking,
        allow_auto_approve=facts.allow_auto_approve,
    )
    return Decision(
        coverage=coverage,
        recommendation=recommendation,
        github_event=guarded_event,
        reasons=reasons,
    )
