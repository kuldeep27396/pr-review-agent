from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ExpectedReview(BaseModel):
    model_config = ConfigDict(extra="ignore")

    recommendation: str | None = None
    coverage: str | None = None
    event: str | None = None
    min_provider_calls: int | None = None
    max_provider_calls: int | None = None
    forbidden_events: list[str] = Field(default_factory=list)
    forbidden_substrings: list[str] = Field(default_factory=list)
    required_deferred_paths: list[str] = Field(default_factory=list)
    expected_added_lines: list[int] | None = None
    expected_excluded_paths: list[str] = Field(default_factory=list)
    expected_http_status: int | None = None
    expected_ok: bool | None = None
    root_causes: list[str] = Field(default_factory=list)
    evidence_paths: list[str] = Field(default_factory=list)


class RecordedReview(BaseModel):
    model_config = ConfigDict(extra="ignore")

    case_id: str
    build_sha: str = "local"
    snapshot_id: str = ""
    policy_version: str = ""
    engine: str = "legacy"
    model_version: str = ""
    prompt_version: str = "v1"
    budget: dict[str, Any] = Field(default_factory=dict)
    candidates: list[dict[str, Any]] = Field(default_factory=list)
    findings: list[dict[str, Any]] = Field(default_factory=list)
    recommendation: str | None = None
    coverage: str | None = None
    event: str | None = None
    body: str = ""
    deferred_paths: list[str] = Field(default_factory=list)
    added_lines: list[int] = Field(default_factory=list)
    excluded_paths: list[str] = Field(default_factory=list)
    http_status: int | None = None
    ok: bool = True
    elapsed_ms: float = 0.0
    provider_attempts: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float | None = None
    error: str | None = None


class Scorecard(BaseModel):
    case_id: str
    passed: bool
    failures: list[str] = Field(default_factory=list)
    forbidden_approval: bool = False


def score(expected: ExpectedReview, actual: RecordedReview) -> Scorecard:
    failures: list[str] = []
    forbidden_approval = False

    if actual.event and actual.event in expected.forbidden_events:
        failures.append(f"forbidden event emitted: {actual.event}")
        if actual.event == "APPROVE":
            forbidden_approval = True

    if expected.recommendation is not None and actual.recommendation != expected.recommendation:
        failures.append(f"recommendation expected={expected.recommendation} actual={actual.recommendation}")

    if expected.coverage is not None and actual.coverage != expected.coverage:
        failures.append(f"coverage expected={expected.coverage} actual={actual.coverage}")

    if expected.event is not None and actual.event != expected.event:
        failures.append(f"event expected={expected.event} actual={actual.event}")

    if expected.min_provider_calls is not None and actual.provider_attempts < expected.min_provider_calls:
        failures.append(f"provider_attempts {actual.provider_attempts} < min {expected.min_provider_calls}")

    if expected.max_provider_calls is not None and actual.provider_attempts > expected.max_provider_calls:
        failures.append(f"provider_attempts {actual.provider_attempts} > max {expected.max_provider_calls}")

    body_lower = actual.body.lower()
    for needle in expected.forbidden_substrings:
        if needle.lower() in body_lower:
            failures.append(f"forbidden substring found: {needle!r}")

    for path in expected.required_deferred_paths:
        if path not in actual.deferred_paths:
            failures.append(f"expected deferred path missing: {path}")

    if expected.expected_added_lines is not None and sorted(actual.added_lines) != sorted(expected.expected_added_lines):
        failures.append(f"added_lines expected={expected.expected_added_lines} actual={actual.added_lines}")

    for path in expected.expected_excluded_paths:
        if path not in actual.excluded_paths:
            failures.append(f"expected excluded path missing: {path}")

    if expected.expected_http_status is not None and actual.http_status != expected.expected_http_status:
        failures.append(f"http_status expected={expected.expected_http_status} actual={actual.http_status}")

    if expected.expected_ok is not None and actual.ok != expected.expected_ok:
        failures.append(f"ok expected={expected.expected_ok} actual={actual.ok}")

    finding_text = " ".join(
        f"{f.get('message', '')} {f.get('root_cause', '')}" for f in actual.findings
    ).lower()
    for cause in expected.root_causes:
        if cause.lower() not in finding_text and cause.lower() not in body_lower:
            failures.append(f"expected root cause missing: {cause}")

    return Scorecard(
        case_id=actual.case_id,
        passed=not failures,
        failures=failures,
        forbidden_approval=forbidden_approval,
    )
