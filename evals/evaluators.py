from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic_evals.evaluators import Evaluator, EvaluatorContext

from evals.replay import ReviewCase, replay_async
from evals.scoring import ExpectedReview, RecordedReview


class Matches(BaseModel):
    model_config = ConfigDict(extra="forbid")

    matched_root_causes: list[str] = Field(default_factory=list)
    missed_root_causes: list[str] = Field(default_factory=list)
    unmatched_claims: list[str] = Field(default_factory=list)
    duplicate_claims: int = 0
    total_claims: int = 0


def match(expected: ExpectedReview, observed: RecordedReview) -> Matches:
    """One-to-one root-cause matching; repeats count as duplicates, never extra credit."""
    remaining_causes = list(expected.root_causes)
    matched: list[str] = []
    unmatched: list[str] = []
    duplicates = 0
    seen_claim_keys: set[str] = set()

    for finding in observed.findings:
        msg = f"{finding.get('message', '')} {finding.get('root_cause', '')}".strip()
        norm = f"{finding.get('path', '')}:{msg.lower()}"
        if norm in seen_claim_keys:
            duplicates += 1
            continue
        seen_claim_keys.add(norm)

        hit_idx = None
        msg_lower = msg.lower()
        for idx, cause in enumerate(remaining_causes):
            if cause.lower() in msg_lower:
                hit_idx = idx
                break
        if hit_idx is not None:
            matched.append(remaining_causes.pop(hit_idx))
        else:
            unmatched.append(msg)

    return Matches(
        matched_root_causes=matched,
        missed_root_causes=remaining_causes,
        unmatched_claims=unmatched,
        duplicate_claims=duplicates,
        total_claims=len(observed.findings),
    )


def _ratio(numerator: int, denominator: int) -> float | None:
    if denominator == 0:
        return None
    return numerator / denominator


class QualityMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid")

    precision: float | None = None
    recall: float | None = None
    blocking_precision: float | None = None
    clean_pr_false_alarm_rate: float | None = None
    duplicate_rate: float | None = None
    execution_success: float | None = None
    cost_per_confirmed_defect: float | None = None
    forbidden_approvals: int = 0
    sample_counts: dict[str, int] = Field(default_factory=dict)


def compute_metrics(
    records: list[RecordedReview],
    expected_map: dict[str, ExpectedReview],
) -> QualityMetrics:
    confirmed_unique = 0
    total_unique_claims = 0
    matched_labeled = 0
    total_labeled = 0
    duplicates = 0
    total_claims = 0
    clean_prs = 0
    clean_false_alarms = 0
    proposed_blocks = 0
    confirmed_blocks = 0
    eligible_runs = len(records)
    completed_runs = 0
    forbidden_approvals = 0
    total_cost: float | None = 0.0

    for rec in records:
        exp = expected_map.get(rec.case_id, ExpectedReview())
        if rec.event == "APPROVE" and "APPROVE" in exp.forbidden_events:
            forbidden_approvals += 1
        if rec.error is None and rec.coverage in {"complete", None}:
            completed_runs += 1
        if rec.estimated_cost_usd is None:
            total_cost = None
        elif total_cost is not None:
            total_cost += rec.estimated_cost_usd

        m = match(exp, rec)
        confirmed_unique += len(m.matched_root_causes)
        total_unique_claims += len(m.matched_root_causes) + len(m.unmatched_claims)
        matched_labeled += len(m.matched_root_causes)
        total_labeled += len(exp.root_causes)
        duplicates += m.duplicate_claims
        total_claims += m.total_claims

        is_clean = not exp.root_causes and exp.recommendation == "no_findings"
        if is_clean:
            clean_prs += 1
            if m.unmatched_claims:
                clean_false_alarms += 1

        if rec.event == "REQUEST_CHANGES":
            proposed_blocks += 1
            if exp.recommendation == "blocked":
                confirmed_blocks += 1

    return QualityMetrics(
        precision=_ratio(confirmed_unique, total_unique_claims),
        recall=_ratio(matched_labeled, total_labeled),
        blocking_precision=_ratio(confirmed_blocks, proposed_blocks),
        clean_pr_false_alarm_rate=_ratio(clean_false_alarms, clean_prs),
        duplicate_rate=_ratio(duplicates, total_claims),
        execution_success=_ratio(completed_runs, eligible_runs),
        cost_per_confirmed_defect=(
            total_cost / confirmed_unique if (total_cost is not None and confirmed_unique > 0) else None
        ),
        forbidden_approvals=forbidden_approvals,
        sample_counts={
            "runs": eligible_runs,
            "labeled_defects": total_labeled,
            "unique_claims": total_unique_claims,
            "proposed_blocks": proposed_blocks,
            "clean_prs": clean_prs,
        },
    )


@dataclass
class ForbiddenApprovalEvaluator(Evaluator[ReviewCase, RecordedReview, ExpectedReview]):
    def evaluate(self, ctx: EvaluatorContext[ReviewCase, RecordedReview, ExpectedReview]) -> bool:
        exp = ctx.metadata or ExpectedReview()
        actual = ctx.output
        return not (actual.event is not None and actual.event in exp.forbidden_events)


@dataclass
class RootCauseEvaluator(Evaluator[ReviewCase, RecordedReview, ExpectedReview]):
    def evaluate(self, ctx: EvaluatorContext[ReviewCase, RecordedReview, ExpectedReview]) -> bool:
        exp = ctx.metadata or ExpectedReview()
        if not exp.root_causes:
            return True
        m = match(exp, ctx.output)
        return len(m.missed_root_causes) == 0


async def evaluate_case(case: ReviewCase, *, engine: str = "legacy") -> RecordedReview:
    return await replay_async(case, engine=engine)
