from __future__ import annotations

from pydantic_evals import Case, Dataset

from evals.evaluators import ForbiddenApprovalEvaluator, RootCauseEvaluator
from evals.replay import ReviewCase, load_suite
from evals.scoring import ExpectedReview


def build_pydantic_eval_dataset(suite: str = "regression") -> Dataset[ReviewCase, object, ExpectedReview]:
    cases, expected_map = load_suite(suite)
    eval_cases: list[Case[ReviewCase, object, ExpectedReview]] = []
    for case in cases:
        eval_cases.append(
            Case(
                name=case.id,
                inputs=case,
                metadata=expected_map.get(case.id, ExpectedReview()),
            )
        )
    return Dataset(
        name=suite,
        cases=eval_cases,
        evaluators=[ForbiddenApprovalEvaluator(), RootCauseEvaluator()],
    )
