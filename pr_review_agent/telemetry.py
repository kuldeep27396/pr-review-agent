from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

TraceStage = Literal[
    "enqueue",
    "claim",
    "snapshot",
    "retrieve",
    "investigate",
    "verify",
    "reconcile",
    "publish",
]

_FORBIDDEN_KEYS = frozenset(
    {"prompt", "source", "content", "body", "response_body", "raw", "token", "api_key", "private_key", "payload"}
)


def sanitize_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """Strip raw payloads, source code, prompts, and credentials before logging or emitting traces."""
    clean: dict[str, Any] = {}
    for key, value in fields.items():
        if key.lower() in _FORBIDDEN_KEYS:
            continue
        if isinstance(value, str) and len(value) > 200:
            clean[key] = value[:200] + "...[truncated]"
        else:
            clean[key] = value
    return clean


class SpanRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    stage: TraceStage
    status: Literal["ok", "error", "skipped", "superseded"] = "ok"
    duration_ms: float = 0.0
    reason_code: str = ""
    labels: dict[str, Any] = Field(default_factory=dict)


class TelemetryCollector:
    """In-memory sanitized trace and bounded-cardinality metric collector."""

    def __init__(self) -> None:
        self.spans: list[SpanRecord] = []
        self.counters: dict[tuple[str, str], int] = {}

    def incr(self, metric: str, label: str = "default", value: int = 1) -> None:
        key = (metric, label)
        self.counters[key] = self.counters.get(key, 0) + value

    def record_span(
        self,
        run_id: str,
        stage: TraceStage,
        *,
        status: Literal["ok", "error", "skipped", "superseded"] = "ok",
        duration_ms: float = 0.0,
        reason_code: str = "",
        **labels: Any,
    ) -> SpanRecord:
        span = SpanRecord(
            run_id=run_id,
            stage=stage,
            status=status,
            duration_ms=duration_ms,
            reason_code=reason_code,
            labels=sanitize_fields(labels),
        )
        self.spans.append(span)
        self.incr(f"stage.{stage}.{status}", label=stage)
        return span

    @contextmanager
    def stage(self, run_id: str, stage: TraceStage, **labels: Any):
        start = time.perf_counter()
        status: Literal["ok", "error", "skipped", "superseded"] = "ok"
        reason_code = ""
        try:
            yield
        except Exception as exc:
            status = "error"
            reason_code = type(exc).__name__.lower()
            raise
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000
            self.record_span(
                run_id,
                stage,
                status=status,
                duration_ms=elapsed_ms,
                reason_code=reason_code,
                **labels,
            )

    def spans_for_run(self, run_id: str) -> list[SpanRecord]:
        return [s for s in self.spans if s.run_id == run_id]
