from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import Agent, UsageLimits

from pr_review_agent.findings import StoredFinding, make_fingerprint
from pr_review_agent.harness import (
    FindingCandidateV2,
    ReviewDeps,
    build_telemetry_hooks,
)
from pr_review_agent.impact import ContextBundle
from pr_review_agent.verification import (
    VerifiedFinding,
    VerifierVerdict,
    parse_primary_location,
    verify_evidence_locally,
)


class PriorFindingCheckVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["fixed", "present", "unknown"]
    reason: str
    start_line: int = Field(default=1, ge=1)
    end_line: int = Field(default=1, ge=1)
    quote: str = ""


_PRIOR_WINDOW_RADIUS = 40


def prior_finding_window(file_content: str, display_line: int) -> tuple[str, int, int]:
    """Numbered source around the finding. Line numbers match the file, not the window."""
    lines = file_content.splitlines()
    if not lines:
        return "", 1, 0
    center = min(max(display_line, 1), len(lines))
    start = max(1, center - _PRIOR_WINDOW_RADIUS)
    end = min(len(lines), center + _PRIOR_WINDOW_RADIUS)
    numbered = "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(start, end + 1))
    return numbered, start, end


def validate_prior_finding_check(
    verdict: PriorFindingCheckVerdict,
    file_content: str,
    *,
    shown: tuple[int, int] | None = None,
) -> bool:
    if verdict.status == "unknown":
        return True
    if not file_content:
        return False
    lines = file_content.splitlines()
    if (
        verdict.start_line > len(lines)
        or verdict.end_line < verdict.start_line
        or verdict.end_line > len(lines)
        or verdict.end_line - verdict.start_line + 1 > 20
        or (shown is not None and (verdict.start_line < shown[0] or verdict.end_line > shown[1]))
    ):
        return False
    quote = (verdict.quote or "").strip()
    if not quote:
        return False
    span = "\n".join(lines[verdict.start_line - 1 : verdict.end_line])
    return quote == span.strip()


PRIOR_FINDING_CHECK_INSTRUCTIONS = """
You are verifying whether a prior review finding is fixed, still present, or unknown in the current file head.
Reply with status (fixed | present | unknown), reason, start_line, end_line, and an exact quote of the source text.
Use the displayed line numbers, but do not include those numbers in the quote.
If you cannot prove fixed or still present from the shown code, return unknown.
""".strip()


async def verify_prior_finding(
    finding: StoredFinding,
    file_content: str,
    *,
    deps: ReviewDeps,
    model: Any,
) -> PriorFindingCheckVerdict:
    if not file_content:
        return PriorFindingCheckVerdict(status="unknown", reason="missing current file content")
    numbered, shown_start, shown_end = prior_finding_window(file_content, finding.display_line)
    prompt = (
        f"Prior review finding:\n"
        f"- Path: {finding.primary_path}\n"
        f"- Symbol: {finding.canonical_symbol}\n"
        f"- Root cause: {finding.root_cause}\n"
        f"- First seen: {finding.first_seen_sha}\n\n"
        f"Current pinned head file ({finding.primary_path}):\n{numbered}"
    )
    verify_deps = ReviewDeps(
        scope=deps.scope,
        snapshot=deps.snapshot,
        budget=deps.budget,
        allowed_providers=deps.allowed_providers,
        pinned_sources=deps.pinned_sources,
        source_reader=deps.source_reader,
        trace_events=deps.trace_events,
        is_verification=True,
    )
    agent = Agent(
        model,
        name="prior_finding_verifier",
        deps_type=ReviewDeps,
        output_type=PriorFindingCheckVerdict,
        instructions=PRIOR_FINDING_CHECK_INSTRUCTIONS,
        retries=1,
        capabilities=[build_telemetry_hooks(verify_deps)],
    )
    try:
        res = await agent.run(prompt, deps=verify_deps, usage_limits=UsageLimits(request_limit=2))
        verdict: PriorFindingCheckVerdict = res.output
        if not validate_prior_finding_check(verdict, file_content, shown=(shown_start, shown_end)):
            return PriorFindingCheckVerdict(status="unknown", reason="invalid line range or quote")
        return verdict
    except Exception:
        verify_deps.record_trace("prior_finding_check_failed")
        return PriorFindingCheckVerdict(status="unknown", reason="verification check failed")

VERIFIER_INSTRUCTIONS = """
You are an independent adversarial code review verifier.
Try to DISPROVE the candidate finding using the pinned source evidence, guards, and tests.
Classify strictly as confirmed, probable, insufficient, contradicted, pre_existing, or duplicate.
You are never given the original reviewer's confidence score.
""".strip()


def build_verifier_agent(model: Any, deps: ReviewDeps) -> Agent[ReviewDeps, VerifierVerdict]:
    return Agent(
        model,
        name="finding_verifier",
        deps_type=ReviewDeps,
        output_type=VerifierVerdict,
        instructions=VERIFIER_INSTRUCTIONS,
        retries=1,
        capabilities=[build_telemetry_hooks(deps)],
    )


async def verify(
    candidate: FindingCandidateV2,
    context: ContextBundle,
    *,
    deps: ReviewDeps,
    model: Any,
) -> VerifiedFinding:
    path, line = parse_primary_location(candidate.primary_location)
    evidence_ok, evidence_errors = verify_evidence_locally(candidate, deps.pinned_sources)
    fp = make_fingerprint(
        candidate.category,
        candidate.affected_symbol,
        candidate.actual or candidate.impact or candidate.primary_location,
        [r.path for r in candidate.evidence_refs],
    )

    if not evidence_ok:
        return VerifiedFinding(
            candidate=candidate,
            status="insufficient",
            reason="; ".join(evidence_errors),
            evidence_refs=candidate.evidence_refs,
            evidence_valid=False,
            path=path,
            line=line,
            fingerprint=fp,
        )

    evidence_text = "\n\n".join(
        f"--- {s.evidence_ref.path}:{s.evidence_ref.start_line}-{s.evidence_ref.end_line} ({s.relationship}) ---\n{s.numbered_text}"
        for s in context.slices[:10]
    )
    # Deliberately omit any self-reported confidence score from the verifier prompt.
    prompt = (
        f"Claim:\n"
        f"- Category: {candidate.category}\n"
        f"- Severity: {candidate.severity}\n"
        f"- Symbol: {candidate.affected_symbol}\n"
        f"- Location: {candidate.primary_location}\n"
        f"- Attribution: {candidate.attribution}\n"
        f"- Trigger: {candidate.trigger}\n"
        f"- Expected: {candidate.expected}\n"
        f"- Actual: {candidate.actual}\n"
        f"- Impact: {candidate.impact}\n\n"
        f"Evidence:\n{evidence_text or 'No extra context slices provided.'}"
    )

    verify_deps = ReviewDeps(
        scope=deps.scope,
        snapshot=deps.snapshot,
        budget=deps.budget,
        allowed_providers=deps.allowed_providers,
        pinned_sources=deps.pinned_sources,
        source_reader=deps.source_reader,
        trace_events=deps.trace_events,
        is_verification=True,
    )
    agent = build_verifier_agent(model, verify_deps)
    try:
        res = await agent.run(prompt, deps=verify_deps, usage_limits=UsageLimits(request_limit=2))
        verdict: VerifierVerdict = res.output
        return VerifiedFinding(
            candidate=candidate,
            status=verdict.status,
            reason=verdict.reason,
            evidence_refs=verdict.evidence_refs or candidate.evidence_refs,
            evidence_valid=True,
            path=path,
            line=line,
            fingerprint=fp,
        )
    except Exception as exc:
        verify_deps.record_trace("verifier_failed", error_type=type(exc).__name__)
        return VerifiedFinding(
            candidate=candidate,
            status="insufficient",
            reason="verifier execution failed",
            evidence_refs=candidate.evidence_refs,
            evidence_valid=True,
            path=path,
            line=line,
            fingerprint=fp,
            verifier_failed=True,
        )
