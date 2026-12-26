# Offline Review Evaluation Suite

Versioned, sanitized fixtures live under `evals/cases/`:

- `inputs.json`: PR snapshots, diffs, and synthetic settings overrides.
- `expected.json`: Expected coverage, recommendations, events, root causes, and forbidden outputs.
- `responses.json`: Scripted LLM responses (replayed offline with zero network access).

Run the suite offline:

```bash
python -m evals.replay --suite regression --offline --engine legacy
python -m evals.replay --suite regression --offline --engine pydantic_ai
python -m evals.replay --suite regression --offline --engine legacy --output reports/baseline.json
```

Any attempted socket or `httpx` request fails the run immediately.
Scripted success verifies pipeline behavior, policy enforcement, and regression invariants—not live model quality.
