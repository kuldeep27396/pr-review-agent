# Release Gates & Progressive Rollout

These engineering targets must be backed by versioned evaluation reports before promoting publication modes.

| Measure | Startup pilot target | Enterprise target |
| --- | ---: | ---: |
| Precision of actionable findings | ≥85% | ≥95% |
| Recall of labeled high-impact defects | ≥75% | ≥90% |
| Precision of proposed blocks (shadow) | ≥95% | ≥98% |
| Approvals after incomplete/failed/stale analysis | 0 | 0 |
| Disclosure of incomplete coverage | 100% | 100% |
| Duplicate comment rate | <5% | <2% |
| Correct inline anchor rate | ≥97% | ≥99% |
| Successful eligible executions | ≥99% | ≥99.9% |
| Small-PR end-to-end p95 including queue | <120 s | <90 s |

## Promotion Sequence

1. **Offline:** unit, graph, worker, replay, and evaluator suites pass on Python 3.11 and 3.12 with zero forbidden decisions.
2. **Shadow (`PUBLICATION_MODE=shadow`):** internal repositories only; compare intended actions against human reviews and exercise crash/reconciliation flows.
3. **Advisory (`PUBLICATION_MODE=advisory`):** comment-only on allowlisted repositories; human remains responsible for merge readiness.
4. **Blocking (`PUBLICATION_MODE=blocking`):** opt in per repository only with measured blocking precision; restricted to verified, introduced high/critical regressions.
5. **Approval (`PUBLICATION_MODE=approval`):** separately authorized and disabled by default; requires complete coverage, successful verification, zero open findings, open PR, and matching head SHA.

## Stop & Rollback

On any false approval, cross-installation leak, repeated remote write, or stale blocking action:

1. Immediately set `PUBLICATION_MODE=off` (deployment-level emergency switch).
2. Reconcile any `publishing`/`ambiguous` publication intents before replay.
3. Revert the worker/web image while keeping the advisory guard intact.
4. Add the incident as an offline regression fixture under `evals/cases/` before resuming promotion.
