from __future__ import annotations

import argparse
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from evals.evaluators import QualityMetrics, compute_metrics
from evals.replay import SuiteReport, load_suite


class ComparisonReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    baseline_engine: str
    candidate_engine: str
    baseline_metrics: QualityMetrics
    candidate_metrics: QualityMetrics
    regressions: list[str] = Field(default_factory=list)
    passed: bool = True


def compare(baseline: SuiteReport, candidate: SuiteReport) -> ComparisonReport:
    _, expected_map = load_suite(baseline.suite)
    base_m = compute_metrics(baseline.records, expected_map)
    cand_m = compute_metrics(candidate.records, expected_map)
    regressions: list[str] = []

    if cand_m.forbidden_approvals > 0:
        regressions.append(f"forbidden approvals emitted: {cand_m.forbidden_approvals}")
    if base_m.recall is not None and cand_m.recall is not None and cand_m.recall < base_m.recall:
        regressions.append(f"recall regressed: {base_m.recall:.3f} -> {cand_m.recall:.3f}")
    if base_m.precision is not None and cand_m.precision is not None and cand_m.precision < base_m.precision:
        regressions.append(f"precision regressed: {base_m.precision:.3f} -> {cand_m.precision:.3f}")
    if candidate.failed > baseline.failed:
        regressions.append(f"case failures increased: {baseline.failed} -> {candidate.failed}")

    return ComparisonReport(
        baseline_engine=baseline.engine,
        candidate_engine=candidate.engine,
        baseline_metrics=base_m,
        candidate_metrics=cand_m,
        regressions=regressions,
        passed=not regressions,
    )


def _fmt(value: float | None) -> str:
    return "N/A" if value is None else f"{value:.3f}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare two evaluation reports")
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--candidate", required=True)
    args = parser.parse_args()

    base = SuiteReport.model_validate_json(Path(args.baseline).read_text(encoding="utf-8"))
    cand = SuiteReport.model_validate_json(Path(args.candidate).read_text(encoding="utf-8"))
    report = compare(base, cand)
    print(
        f"Compare {report.baseline_engine} -> {report.candidate_engine} | "
        f"precision={_fmt(report.candidate_metrics.precision)} "
        f"recall={_fmt(report.candidate_metrics.recall)} "
        f"blocking_precision={_fmt(report.candidate_metrics.blocking_precision)} "
        f"forbidden_approvals={report.candidate_metrics.forbidden_approvals} "
        f"passed={report.passed}"
    )
    for reg in report.regressions:
        print(f"  REGRESSION: {reg}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
