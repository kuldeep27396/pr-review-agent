from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from pr_review_agent.diff import extract_added_lines
from pr_review_agent.findings import make_fingerprint
from pr_review_agent.harness import EvidenceRef, FindingCandidateV2, validate_evidence_ref
from pr_review_agent.models import ReviewComment

VerificationStatus = Literal[
    "confirmed",
    "probable",
    "insufficient",
    "contradicted",
    "pre_existing",
    "duplicate",
]

_SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}
_STATUS_RANK = {"confirmed": 0, "probable": 1, "insufficient": 2, "pre_existing": 3, "contradicted": 4, "duplicate": 5}


class VerifierVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: VerificationStatus
    reason: str
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)


class VerifiedFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate: FindingCandidateV2
    status: VerificationStatus
    reason: str
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    evidence_valid: bool = False
    path: str = ""
    line: int = 1
    fingerprint: str = ""
    verifier_failed: bool = False

    @property
    def qualifies_for_blocking(self) -> bool:
        return (
            self.status == "confirmed"
            and self.evidence_valid
            and self.candidate.attribution == "introduced"
            and self.candidate.severity in {"high", "critical"}
        )

    @property
    def is_actionable(self) -> bool:
        return self.status in {"confirmed", "probable"} and self.candidate.attribution != "pre_existing"


class PublicationPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    inline_comments: list[ReviewComment] = Field(default_factory=list)
    summary_actionable: list[VerifiedFinding] = Field(default_factory=list)
    summary_blockers: list[VerifiedFinding] = Field(default_factory=list)
    uncertain_or_preexisting: list[VerifiedFinding] = Field(default_factory=list)
    deduped_duplicates: list[VerifiedFinding] = Field(default_factory=list)
    inline_limit: int = 0


def parse_primary_location(location: str) -> tuple[str, int]:
    match = re.match(r"^(.+?):(\d+)$", location.strip())
    if match:
        return match.group(1), max(1, int(match.group(2)))
    return location.strip(), 1


def verify_evidence_locally(
    candidate: FindingCandidateV2,
    pinned_sources: dict[tuple[str, str], str],
) -> tuple[bool, list[str]]:
    errors: list[str] = []
    for ref in candidate.evidence_refs:
        src = pinned_sources.get((ref.commit_sha, ref.path))
        ok, reason = validate_evidence_ref(ref, src)
        if not ok:
            errors.append(reason)
    return len(errors) == 0, errors


def _format_verified_comment(finding: VerifiedFinding) -> str:
    cand = finding.candidate
    path, line = finding.path, finding.line
    header = f"**{cand.severity.upper()} {cand.category}** ({finding.status}) — `{path}:{line}`"
    parts = [header]
    if cand.evidence_refs:
        support = ", ".join(f"`{r.path}:{r.start_line}`" for r in cand.evidence_refs[:3])
        parts.append(f"Evidence: {support}")
    if cand.trigger or cand.expected or cand.actual:
        parts.append(f"Trigger: {cand.trigger}. Expected: {cand.expected}. Actual: {cand.actual}.")
    elif cand.impact:
        parts.append(cand.impact)
    if cand.suggested_fix:
        parts.append(f"Fix: {cand.suggested_fix}")
    if cand.regression_test:
        parts.append(f"Test: {cand.regression_test}")
    return "\n".join(parts)


def rank(
    findings: list[VerifiedFinding],
    inline_limit: int,
    *,
    patches_by_path: dict[str, str] | None = None,
    suppress_inline_fingerprints: set[str] | None = None,
) -> PublicationPlan:
    """Merge duplicate root causes, rank by verified impact and evidence quality, and assign valid diff anchors."""
    patches = patches_by_path or {}
    suppressed = suppress_inline_fingerprints or set()

    # Deterministic priority order: status -> severity -> valid evidence -> path -> line.
    ordered = sorted(
        findings,
        key=lambda f: (
            _STATUS_RANK.get(f.status, 9),
            _SEVERITY_RANK.get(f.candidate.severity, 9),
            0 if f.evidence_valid else 1,
            f.path,
            f.line,
        ),
    )

    seen_fps: set[str] = set()
    unique_actionable: list[VerifiedFinding] = []
    uncertain: list[VerifiedFinding] = []
    duplicates: list[VerifiedFinding] = []

    for f in ordered:
        fp = f.fingerprint or make_fingerprint(
            f.candidate.category,
            f.candidate.affected_symbol,
            f.candidate.actual or f.candidate.impact or f.candidate.primary_location,
            [r.path for r in f.candidate.evidence_refs],
        )
        f = f.model_copy(update={"fingerprint": fp})
        if f.status in {"contradicted"}:
            continue
        if f.status in {"insufficient", "pre_existing"}:
            uncertain.append(f)
            continue
        if f.status == "duplicate" or fp in seen_fps:
            duplicates.append(f.model_copy(update={"status": "duplicate"}))
            continue
        seen_fps.add(fp)
        unique_actionable.append(f)

    inline_comments: list[ReviewComment] = []
    summary_actionable: list[VerifiedFinding] = []
    summary_blockers: list[VerifiedFinding] = []

    for f in unique_actionable:
        if f.qualifies_for_blocking:
            summary_blockers.append(f)
        valid_lines = extract_added_lines(patches.get(f.path, "")) if f.path in patches else set()
        can_inline = (
            len(inline_comments) < max(0, inline_limit)
            and f.fingerprint not in suppressed
            and (not patches or f.line in valid_lines)
        )
        if can_inline:
            inline_comments.append(
                ReviewComment(
                    path=f.path,
                    line=f.line,
                    body=_format_verified_comment(f),
                )
            )
        summary_actionable.append(f)

    return PublicationPlan(
        inline_comments=inline_comments,
        summary_actionable=summary_actionable,
        summary_blockers=summary_blockers,
        uncertain_or_preexisting=uncertain,
        deduped_duplicates=duplicates,
        inline_limit=inline_limit,
    )


def render_concise_review(
    *,
    recommendation: str,
    coverage: str,
    plan: PublicationPlan,
    carried_count: int = 0,
    resolved_count: int = 0,
    limitations: list[str] | None = None,
    carried_findings: list[object] | None = None,
    resolved_findings: list[object] | None = None,
) -> str:
    """Render one authoritative recommendation without generic diagrams or repeated decisions."""
    lines = [
        "## PR Review",
        "",
        f"**Recommendation:** `{recommendation}` | **Coverage:** `{coverage}` | "
        f"**New:** {len(plan.summary_actionable)} | **Carried:** {carried_count} | **Resolved:** {resolved_count} | "
        f"**Inline posted:** {len(plan.inline_comments)}",
    ]

    if plan.summary_blockers:
        lines.extend(["", "### Blocking Findings"])
        for f in plan.summary_blockers:
            lines.append(f"- `{f.path}:{f.line}` [{f.candidate.severity}/{f.candidate.category}] {f.candidate.actual or f.candidate.impact}")
            if f.candidate.suggested_fix:
                lines.append(f"  - Fix: {f.candidate.suggested_fix}")
            if f.candidate.regression_test:
                lines.append(f"  - Test: {f.candidate.regression_test}")

    non_blocking = [f for f in plan.summary_actionable if f not in plan.summary_blockers]
    if non_blocking:
        lines.extend(["", "### Actionable Findings"])
        for f in non_blocking:
            lines.append(f"- `{f.path}:{f.line}` [{f.candidate.severity}/{f.candidate.category}] {f.candidate.actual or f.candidate.impact}")

    if carried_findings:
        lines.extend(["", "### Carried Prior Findings"])
        for cf in carried_findings:
            path = getattr(cf, "primary_path", "")
            line_no = getattr(cf, "display_line", 1)
            sev = getattr(cf, "severity", "")
            status = getattr(cf, "status", "")
            cause = getattr(cf, "root_cause", "")
            lines.append(f"- `{path}:{line_no}` [{sev}/{status}] {cause}")

    if resolved_findings:
        lines.extend(["", "### Resolved Findings"])
        for rf in resolved_findings:
            path = getattr(rf, "primary_path", "")
            line_no = getattr(rf, "display_line", 1)
            sha = getattr(rf, "resolved_sha", "") or ""
            ev = getattr(rf, "resolution_evidence", "") or ""
            cause = getattr(rf, "root_cause", "")
            ref = f" ({ev} at `{sha[:12]}`)" if sha or ev else ""
            lines.append(f"- `{path}:{line_no}` resolved{ref}: {cause}")

    if plan.uncertain_or_preexisting:
        lines.extend(["", "### Needs Context / Pre-existing"])
        for f in plan.uncertain_or_preexisting:
            lines.append(f"- `{f.path}:{f.line}` ({f.status}) {f.reason}")

    if limitations:
        lines.extend(["", "### Limitations"])
        for lim in limitations:
            lines.append(f"- {lim}")

    return "\n".join(lines)
