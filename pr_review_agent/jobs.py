from __future__ import annotations

import asyncio
import hashlib
import json
import random
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

JobState = Literal["queued", "running", "succeeded", "failed", "superseded", "cancelled"]
TriggerType = Literal["review", "rerun", "answer"]


class DurabilityUnavailableError(RuntimeError):
    """Raised when the durable job store cannot commit or read state."""


class AcceptedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    installation_id: int
    delivery_id: str
    event_type: str
    action: str
    repository_id: str
    pr_number: int
    trigger_type: TriggerType
    base_sha: str = ""
    merge_base_sha: str = ""
    head_sha: str = ""
    request_id: str | None = None
    payload_ref: dict[str, Any] = Field(default_factory=dict)

    @property
    def request_key(self) -> str:
        if self.trigger_type in {"rerun", "answer"}:
            if self.request_id:
                raw = f"{self.trigger_type}:{self.request_id}"
            else:
                raw = f"{self.trigger_type}:{self.head_sha}:{self.delivery_id}"
        else:
            raw = f"auto:{self.action}:{self.base_sha}:{self.head_sha}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def derive_run_id(event: AcceptedEvent) -> str:
    if event.trigger_type in {"rerun", "answer"} and event.request_id:
        parts = [
            event.installation_id,
            event.repository_id,
            event.pr_number,
            event.trigger_type,
            event.request_id,
        ]
        return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode("utf-8")).hexdigest()[:32]
    return uuid.uuid4().hex


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    installation_id: int
    delivery_id: str
    run_id: str
    status: Literal["accepted", "duplicate"] = "accepted"
    generation: int = 1
    received_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class Lease(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    installation_id: int
    repository_id: str
    pr_number: int
    action: str
    trigger_type: TriggerType
    base_sha: str = ""
    merge_base_sha: str = ""
    head_sha: str = ""
    generation: int = 1
    lease_owner: str
    lease_version: int
    lease_until: datetime
    attempts: int
    max_attempts: int = 3
    payload_ref: dict[str, Any] = Field(default_factory=dict)


class RunResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["succeeded", "failed", "retry", "superseded", "cancelled"]
    error_code: str = ""
    retry_after_seconds: float | None = None


class JobRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    installation_id: int
    repository_id: str
    pr_number: int
    action: str
    trigger_type: TriggerType
    base_sha: str = ""
    merge_base_sha: str = ""
    head_sha: str = ""
    request_key: str
    generation: int = 1
    state: JobState = "queued"
    payload_ref: dict[str, Any] = Field(default_factory=dict)
    available_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    lease_owner: str | None = None
    lease_until: datetime | None = None
    lease_version: int = 0
    attempts: int = 0
    max_attempts: int = 3
    last_error_code: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


def compute_backoff_seconds(attempts: int, retry_after_seconds: float | None = None) -> float:
    if retry_after_seconds is not None and retry_after_seconds > 0:
        return min(retry_after_seconds, 3600.0)
    base = min(300.0, 2.0 ** max(0, attempts))
    jitter = random.uniform(0.0, base * 0.25)
    return base + jitter


class JobStore(Protocol):
    async def accept(self, event: AcceptedEvent) -> Receipt: ...
    async def claim(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 60,
        max_per_installation: int = 2,
    ) -> Lease | None: ...
    async def heartbeat(self, lease: Lease, *, lease_seconds: int = 60) -> bool: ...
    async def pin_snapshot(self, lease: Lease, snapshot: Any) -> bool: ...
    async def finish(self, lease: Lease, result: RunResult) -> bool: ...
    async def get_run(self, run_id: str) -> JobRecord | None: ...
    async def replay_run(self, run_id: str) -> bool: ...
    async def is_latest_generation(self, run_id: str) -> bool: ...
    async def queue_metrics(self) -> dict[str, Any]: ...
    async def check_ready(self) -> bool: ...
    async def aclose(self) -> None: ...


class InMemoryJobStore:
    """Transactional in-memory implementation matching PostgresJobStore semantics for offline tests."""

    def __init__(self, *, max_attempts: int = 3, max_retained_records: int = 1000) -> None:
        self._lock = asyncio.Lock()
        self._max_attempts = max_attempts
        self._max_retained_records = max_retained_records
        self._deliveries: dict[tuple[int, str], Receipt] = {}
        self._runs: dict[str, JobRecord] = {}
        self._request_index: dict[tuple[int, str, int, str], str] = {}
        self._review_gen: dict[tuple[int, str, int], int] = {}
        self._scope_gen: dict[tuple[int, str, int], int] = {}
        self._last_served_installation: dict[int, float] = {}
        self._seq = 0
        self._pending_evictions: set[str] = set()
        self.fail_next_accept: Exception | None = None
        self.healthy: bool = True

    def _prune_locked(self) -> set[str]:
        if len(self._runs) <= self._max_retained_records:
            return set()
        terminal = [
            (r.updated_at, r.run_id)
            for r in self._runs.values()
            if r.state in {"succeeded", "failed", "superseded", "cancelled"}
        ]
        terminal.sort()
        excess = len(self._runs) - self._max_retained_records
        removed_ids: set[str] = set()
        for _, rid in terminal[:excess]:
            rec = self._runs.pop(rid, None)
            if rec is not None:
                removed_ids.add(rid)
                rkey = (rec.installation_id, rec.repository_id, rec.pr_number, rec.request_key)
                if self._request_index.get(rkey) == rid:
                    self._request_index.pop(rkey, None)
        if removed_ids:
            stale_deliveries = [dk for dk, rcpt in self._deliveries.items() if rcpt.run_id in removed_ids]
            for dk in stale_deliveries:
                self._deliveries.pop(dk, None)
            self._pending_evictions.update(removed_ids)
        return removed_ids

    async def drain_evicted_run_ids(self) -> set[str]:
        async with self._lock:
            # Never evict a run ID that has been re-accepted/reactivated in the meantime.
            evictable = {rid for rid in self._pending_evictions if rid not in self._runs}
            self._pending_evictions.clear()
            return evictable

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    async def release_failed_inline(self, installation_id: int, delivery_id: str, run_id: str) -> set[str]:
        """Release a failed inline execution so redeliveries or retries can execute again."""
        async with self._lock:
            rec = self._runs.pop(run_id, None)
            if rec is not None:
                rkey = (rec.installation_id, rec.repository_id, rec.pr_number, rec.request_key)
                if self._request_index.get(rkey) == run_id:
                    self._request_index.pop(rkey, None)
            stale_deliveries = [dk for dk, rcpt in self._deliveries.items() if rcpt.run_id == run_id]
            for dk in stale_deliveries:
                self._deliveries.pop(dk, None)
            self._deliveries.pop((installation_id, delivery_id), None)
            return {run_id}

    async def mark_inline_succeeded(self, run_id: str) -> set[str]:
        """Mark an inline run succeeded so subsequent duplicates remain suppressed."""
        async with self._lock:
            rec = self._runs.get(run_id)
            if rec is not None:
                rec.state = "succeeded"
                rec.updated_at = self._now()
            return self._prune_locked()

    async def accept(self, event: AcceptedEvent) -> Receipt:
        async with self._lock:
            if not self.healthy:
                raise DurabilityUnavailableError("job store unavailable")
            if self.fail_next_accept is not None:
                exc = self.fail_next_accept
                self.fail_next_accept = None
                raise DurabilityUnavailableError(str(exc)) from exc

            dkey = (event.installation_id, event.delivery_id)
            if dkey in self._deliveries:
                prior = self._deliveries[dkey]
                return prior.model_copy(update={"status": "duplicate"})

            rkey = (event.installation_id, event.repository_id, event.pr_number, event.request_key)
            now = self._now()
            if rkey in self._request_index:
                run = self._runs[self._request_index[rkey]]
                receipt = Receipt(
                    installation_id=event.installation_id,
                    delivery_id=event.delivery_id,
                    run_id=run.run_id,
                    status="duplicate",
                    generation=run.generation,
                    received_at=now,
                )
                self._deliveries[dkey] = receipt
                return receipt

            scope_key = (event.installation_id, event.repository_id, event.pr_number)
            generation = self._scope_gen.get(scope_key, 0) + 1
            self._scope_gen[scope_key] = generation
            if event.trigger_type == "review":
                self._review_gen[scope_key] = generation

            # Mark earlier pending/queued automatic runs for the same PR superseded on new push.
            if event.trigger_type == "review":
                for existing in self._runs.values():
                    if (
                        existing.installation_id == event.installation_id
                        and existing.repository_id == event.repository_id
                        and existing.pr_number == event.pr_number
                        and existing.trigger_type == "review"
                        and existing.state == "queued"
                    ):
                        existing.state = "superseded"
                        existing.updated_at = now

            run_id = derive_run_id(event)
            record = JobRecord(
                run_id=run_id,
                installation_id=event.installation_id,
                repository_id=event.repository_id,
                pr_number=event.pr_number,
                action=event.action,
                trigger_type=event.trigger_type,
                base_sha=event.base_sha,
                merge_base_sha=event.merge_base_sha,
                head_sha=event.head_sha,
                request_key=event.request_key,
                generation=generation,
                state="queued",
                payload_ref=dict(event.payload_ref),
                available_at=now,
                max_attempts=self._max_attempts,
                created_at=now,
                updated_at=now,
            )
            self._runs[run_id] = record
            self._request_index[rkey] = run_id
            receipt = Receipt(
                installation_id=event.installation_id,
                delivery_id=event.delivery_id,
                run_id=run_id,
                status="accepted",
                generation=generation,
                received_at=now,
            )
            self._deliveries[dkey] = receipt
            self._prune_locked()
            return receipt

    async def claim(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 60,
        max_per_installation: int = 2,
    ) -> Lease | None:
        async with self._lock:
            now = self._now()
            active_by_inst: dict[int, int] = {}
            for run in self._runs.values():
                if run.state == "running" and run.lease_until and run.lease_until > now:
                    active_by_inst[run.installation_id] = active_by_inst.get(run.installation_id, 0) + 1

            candidates: list[JobRecord] = []
            for run in self._runs.values():
                if active_by_inst.get(run.installation_id, 0) >= max_per_installation:
                    continue
                is_queued_ready = run.state == "queued" and run.available_at <= now
                is_expired = run.state == "running" and run.lease_until is not None and run.lease_until <= now
                if is_queued_ready or is_expired:
                    candidates.append(run)

            if not candidates:
                return None

            # Fair scheduling: prioritize least-recently-served installation, then oldest created_at.
            candidates.sort(
                key=lambda r: (
                    self._last_served_installation.get(r.installation_id, 0.0),
                    r.created_at,
                )
            )
            chosen = candidates[0]
            self._seq += 1
            self._last_served_installation[chosen.installation_id] = float(self._seq)
            chosen.state = "running"
            chosen.lease_owner = worker_id
            chosen.lease_version += 1
            chosen.lease_until = now + timedelta(seconds=lease_seconds)
            chosen.attempts += 1
            chosen.updated_at = now

            return Lease(
                run_id=chosen.run_id,
                installation_id=chosen.installation_id,
                repository_id=chosen.repository_id,
                pr_number=chosen.pr_number,
                action=chosen.action,
                trigger_type=chosen.trigger_type,
                base_sha=chosen.base_sha,
                merge_base_sha=chosen.merge_base_sha,
                head_sha=chosen.head_sha,
                generation=chosen.generation,
                lease_owner=worker_id,
                lease_version=chosen.lease_version,
                lease_until=chosen.lease_until,
                attempts=chosen.attempts,
                max_attempts=chosen.max_attempts,
                payload_ref=dict(chosen.payload_ref),
            )

    async def heartbeat(self, lease: Lease, *, lease_seconds: int = 60) -> bool:
        async with self._lock:
            run = self._runs.get(lease.run_id)
            if not run or run.state != "running":
                return False
            if run.lease_owner != lease.lease_owner or run.lease_version != lease.lease_version:
                return False
            now = self._now()
            run.lease_until = now + timedelta(seconds=lease_seconds)
            run.updated_at = now
            return True

    async def pin_snapshot(self, lease: Lease, snapshot: Any) -> bool:
        async with self._lock:
            run = self._runs.get(lease.run_id)
            now = self._now()
            if not run or run.state != "running":
                return False
            if run.lease_until is None or run.lease_until <= now:
                return False
            if run.lease_owner != lease.lease_owner or run.lease_version != lease.lease_version:
                return False
            if (
                run.installation_id != snapshot.scope.installation_id
                or str(run.repository_id) != str(snapshot.scope.repository_id)
                or run.pr_number != snapshot.scope.pr_number
            ):
                return False
            for field in ("base_sha", "merge_base_sha", "head_sha"):
                existing = getattr(run, field)
                incoming = getattr(snapshot, field)
                if existing and incoming != existing:
                    return False
            if not run.base_sha and snapshot.base_sha:
                run.base_sha = snapshot.base_sha
            if not run.merge_base_sha and snapshot.merge_base_sha:
                run.merge_base_sha = snapshot.merge_base_sha
            if not run.head_sha and snapshot.head_sha:
                run.head_sha = snapshot.head_sha
            run.updated_at = now
            return True

    async def finish(self, lease: Lease, result: RunResult) -> bool:
        async with self._lock:
            run = self._runs.get(lease.run_id)
            if not run or run.state != "running":
                return False
            if run.lease_owner != lease.lease_owner or run.lease_version != lease.lease_version:
                return False
            now = self._now()
            if result.status == "retry":
                if run.attempts >= run.max_attempts:
                    run.state = "failed"
                    run.last_error_code = result.error_code or "max_attempts_exhausted"
                else:
                    delay = compute_backoff_seconds(run.attempts, result.retry_after_seconds)
                    run.state = "queued"
                    run.available_at = now + timedelta(seconds=delay)
                    run.last_error_code = result.error_code
            else:
                run.state = result.status
                run.last_error_code = result.error_code
            run.lease_owner = None
            run.lease_until = None
            run.updated_at = now
            self._prune_locked()
            return True

    async def expire_lease_for_test(self, run_id: str) -> None:
        async with self._lock:
            run = self._runs[run_id]
            run.lease_until = self._now() - timedelta(seconds=1)

    async def get_run(self, run_id: str) -> JobRecord | None:
        async with self._lock:
            rec = self._runs.get(run_id)
            return rec.model_copy(deep=True) if rec else None

    async def replay_run(self, run_id: str) -> bool:
        async with self._lock:
            run = self._runs.get(run_id)
            if not run or run.state not in {"failed", "cancelled", "superseded"}:
                return False
            now = self._now()
            run.state = "queued"
            run.attempts = 0
            run.last_error_code = ""
            run.available_at = now
            run.lease_owner = None
            run.lease_until = None
            run.updated_at = now
            self._prune_locked()
            return True

    async def is_latest_generation(self, run_id: str) -> bool:
        async with self._lock:
            run = self._runs.get(run_id)
            if not run:
                return False
            # Independent questions and explicit /staff-review reruns must never be
            # superseded by automatic reviews or other comments.
            if run.trigger_type != "review":
                return True
            scope_key = (run.installation_id, run.repository_id, run.pr_number)
            return run.generation >= self._review_gen.get(scope_key, 0)

    async def queue_metrics(self) -> dict[str, Any]:
        async with self._lock:
            now = self._now()
            counts: dict[str, int] = {}
            oldest_age = 0.0
            for run in self._runs.values():
                counts[run.state] = counts.get(run.state, 0) + 1
                if run.state == "queued":
                    oldest_age = max(oldest_age, (now - run.created_at).total_seconds())
            return {"counts": counts, "oldest_queued_seconds": oldest_age}

    async def check_ready(self) -> bool:
        return self.healthy

    async def aclose(self) -> None:
        return None


class PostgresJobStore:
    """PostgreSQL-backed durable delivery and leased review job queue (psycopg v3 async)."""

    def __init__(self, database_url: str, *, max_attempts: int = 3) -> None:
        self.database_url = database_url
        self._max_attempts = max_attempts
        self._pool: Any = None

    async def open(self) -> None:
        if self._pool is not None:
            return
        from psycopg_pool import AsyncConnectionPool

        self._pool = AsyncConnectionPool(self.database_url, open=False, min_size=1, max_size=10)
        await self._pool.open()

    async def apply_migrations(self, migrations_dir: Path | None = None) -> None:
        await self.open()
        directory = migrations_dir or (Path(__file__).resolve().parent.parent / "migrations")
        for sql_file in sorted(directory.glob("*.sql")):
            sql = sql_file.read_text(encoding="utf-8")
            async with self._pool.connection() as conn:
                async with conn.transaction():
                    await conn.execute(sql)

    async def accept(self, event: AcceptedEvent) -> Receipt:
        await self.open()
        try:
            async with self._pool.connection() as conn:
                async with conn.transaction():
                    cur = await conn.execute(
                        """
                        SELECT run_id, receipt_status, received_at
                        FROM deliveries
                        WHERE installation_id = %s AND delivery_id = %s
                        """,
                        (event.installation_id, event.delivery_id),
                    )
                    existing_del = await cur.fetchone()
                    if existing_del is not None:
                        run_id, _, received_at = existing_del
                        cur = await conn.execute(
                            "SELECT generation FROM review_runs WHERE run_id = %s",
                            (run_id,),
                        )
                        row = await cur.fetchone()
                        return Receipt(
                            installation_id=event.installation_id,
                            delivery_id=event.delivery_id,
                            run_id=run_id,
                            status="duplicate",
                            generation=int(row[0]) if row else 1,
                            received_at=received_at,
                        )

                    cur = await conn.execute(
                        """
                        SELECT run_id, generation
                        FROM review_runs
                        WHERE installation_id = %s
                          AND repository_id = %s
                          AND pr_number = %s
                          AND request_key = %s
                        """,
                        (event.installation_id, event.repository_id, event.pr_number, event.request_key),
                    )
                    existing_run = await cur.fetchone()
                    if existing_run is not None:
                        run_id, generation = existing_run
                        await conn.execute(
                            """
                            INSERT INTO deliveries (installation_id, delivery_id, event_type, action, run_id, receipt_status)
                            VALUES (%s, %s, %s, %s, %s, 'duplicate')
                            """,
                            (event.installation_id, event.delivery_id, event.event_type, event.action, run_id),
                        )
                        return Receipt(
                            installation_id=event.installation_id,
                            delivery_id=event.delivery_id,
                            run_id=run_id,
                            status="duplicate",
                            generation=int(generation),
                        )

                    cur = await conn.execute(
                        """
                        SELECT COALESCE(MAX(generation), 0) + 1
                        FROM review_runs
                        WHERE installation_id = %s AND repository_id = %s AND pr_number = %s
                        """,
                        (event.installation_id, event.repository_id, event.pr_number),
                    )
                    next_gen = int((await cur.fetchone())[0])

                    if event.trigger_type == "review":
                        await conn.execute(
                            """
                            UPDATE review_runs
                            SET state = 'superseded', updated_at = NOW()
                            WHERE installation_id = %s
                              AND repository_id = %s
                              AND pr_number = %s
                              AND trigger_type = 'review'
                              AND state = 'queued'
                            """,
                            (event.installation_id, event.repository_id, event.pr_number),
                        )

                    run_id = derive_run_id(event)
                    await conn.execute(
                        """
                        INSERT INTO review_runs (
                            run_id, installation_id, repository_id, pr_number, action, trigger_type,
                            base_sha, merge_base_sha, head_sha, request_key, generation, state,
                            payload_ref, max_attempts
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'queued', %s::jsonb, %s)
                        """,
                        (
                            run_id,
                            event.installation_id,
                            event.repository_id,
                            event.pr_number,
                            event.action,
                            event.trigger_type,
                            event.base_sha,
                            event.merge_base_sha,
                            event.head_sha,
                            event.request_key,
                            next_gen,
                            json.dumps(event.payload_ref),
                            self._max_attempts,
                        ),
                    )
                    await conn.execute(
                        """
                        INSERT INTO deliveries (installation_id, delivery_id, event_type, action, run_id, receipt_status)
                        VALUES (%s, %s, %s, %s, %s, 'accepted')
                        """,
                        (event.installation_id, event.delivery_id, event.event_type, event.action, run_id),
                    )
                    return Receipt(
                        installation_id=event.installation_id,
                        delivery_id=event.delivery_id,
                        run_id=run_id,
                        status="accepted",
                        generation=next_gen,
                    )
        except Exception as exc:
            raise DurabilityUnavailableError("failed to commit delivery and job") from exc

    async def claim(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 60,
        max_per_installation: int = 2,
    ) -> Lease | None:
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    """
                    WITH active_counts AS (
                        SELECT installation_id, COUNT(*) AS active_cnt
                        FROM review_runs
                        WHERE state = 'running' AND lease_until > NOW()
                        GROUP BY installation_id
                    ),
                    candidate AS (
                        SELECT r.run_id
                        FROM review_runs r
                        LEFT JOIN active_counts a ON a.installation_id = r.installation_id
                        WHERE (
                            (r.state = 'queued' AND r.available_at <= NOW())
                            OR (r.state = 'running' AND r.lease_until <= NOW())
                        )
                        AND COALESCE(a.active_cnt, 0) < %s
                        ORDER BY r.available_at ASC, r.created_at ASC
                        LIMIT 1
                        FOR UPDATE OF r SKIP LOCKED
                    )
                    UPDATE review_runs r
                    SET state = 'running',
                        lease_owner = %s,
                        lease_version = r.lease_version + 1,
                        lease_until = NOW() + (%s || ' seconds')::interval,
                        attempts = r.attempts + 1,
                        updated_at = NOW()
                    FROM candidate c
                    WHERE r.run_id = c.run_id
                    RETURNING
                        r.run_id, r.installation_id, r.repository_id, r.pr_number,
                        r.action, r.trigger_type, r.base_sha, r.merge_base_sha, r.head_sha,
                        r.generation, r.lease_owner, r.lease_version, r.lease_until,
                        r.attempts, r.max_attempts, r.payload_ref
                    """,
                    (max_per_installation, worker_id, lease_seconds),
                )
                row = await cur.fetchone()
                if row is None:
                    return None
                return Lease(
                    run_id=row[0],
                    installation_id=row[1],
                    repository_id=row[2],
                    pr_number=row[3],
                    action=row[4],
                    trigger_type=row[5],
                    base_sha=row[6],
                    merge_base_sha=row[7],
                    head_sha=row[8],
                    generation=row[9],
                    lease_owner=row[10],
                    lease_version=row[11],
                    lease_until=row[12],
                    attempts=row[13],
                    max_attempts=row[14],
                    payload_ref=row[15] if isinstance(row[15], dict) else json.loads(row[15] or "{}"),
                )

    async def heartbeat(self, lease: Lease, *, lease_seconds: int = 60) -> bool:
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    """
                    UPDATE review_runs
                    SET lease_until = NOW() + (%s || ' seconds')::interval,
                        updated_at = NOW()
                    WHERE run_id = %s
                      AND state = 'running'
                      AND lease_owner = %s
                      AND lease_version = %s
                    """,
                    (lease_seconds, lease.run_id, lease.lease_owner, lease.lease_version),
                )
                return cur.rowcount == 1

    async def pin_snapshot(self, lease: Lease, snapshot: Any) -> bool:
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    """
                    UPDATE review_runs
                    SET base_sha = CASE WHEN base_sha = '' THEN %s ELSE base_sha END,
                        merge_base_sha = CASE WHEN merge_base_sha = '' THEN %s ELSE merge_base_sha END,
                        head_sha = CASE WHEN head_sha = '' THEN %s ELSE head_sha END,
                        updated_at = NOW()
                    WHERE run_id = %s
                      AND state = 'running'
                      AND lease_until > NOW()
                      AND lease_owner = %s
                      AND lease_version = %s
                      AND installation_id = %s
                      AND repository_id = %s
                      AND pr_number = %s
                      AND (base_sha = '' OR base_sha = %s)
                      AND (merge_base_sha = '' OR merge_base_sha = %s)
                      AND (head_sha = '' OR head_sha = %s)
                    """,
                    (
                        snapshot.base_sha,
                        snapshot.merge_base_sha,
                        snapshot.head_sha,
                        lease.run_id,
                        lease.lease_owner,
                        lease.lease_version,
                        snapshot.scope.installation_id,
                        str(snapshot.scope.repository_id),
                        snapshot.scope.pr_number,
                        snapshot.base_sha,
                        snapshot.merge_base_sha,
                        snapshot.head_sha,
                    ),
                )
                return cur.rowcount == 1

    async def finish(self, lease: Lease, result: RunResult) -> bool:
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.transaction():
                if result.status == "retry":
                    if lease.attempts >= lease.max_attempts:
                        cur = await conn.execute(
                            """
                            UPDATE review_runs
                            SET state = 'failed',
                                last_error_code = %s,
                                lease_owner = NULL,
                                lease_until = NULL,
                                updated_at = NOW()
                            WHERE run_id = %s
                              AND state = 'running'
                              AND lease_owner = %s
                              AND lease_version = %s
                            """,
                            (
                                result.error_code or "max_attempts_exhausted",
                                lease.run_id,
                                lease.lease_owner,
                                lease.lease_version,
                            ),
                        )
                        return cur.rowcount == 1
                    delay = compute_backoff_seconds(lease.attempts, result.retry_after_seconds)
                    cur = await conn.execute(
                        """
                        UPDATE review_runs
                        SET state = 'queued',
                            available_at = NOW() + (%s || ' seconds')::interval,
                            last_error_code = %s,
                            lease_owner = NULL,
                            lease_until = NULL,
                            updated_at = NOW()
                        WHERE run_id = %s
                          AND state = 'running'
                          AND lease_owner = %s
                          AND lease_version = %s
                        """,
                        (delay, result.error_code, lease.run_id, lease.lease_owner, lease.lease_version),
                    )
                    return cur.rowcount == 1

                cur = await conn.execute(
                    """
                    UPDATE review_runs
                    SET state = %s,
                        last_error_code = %s,
                        lease_owner = NULL,
                        lease_until = NULL,
                        updated_at = NOW()
                    WHERE run_id = %s
                      AND state = 'running'
                      AND lease_owner = %s
                      AND lease_version = %s
                    """,
                    (result.status, result.error_code, lease.run_id, lease.lease_owner, lease.lease_version),
                )
                return cur.rowcount == 1

    async def get_run(self, run_id: str) -> JobRecord | None:
        await self.open()
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT run_id, installation_id, repository_id, pr_number, action, trigger_type,
                       base_sha, merge_base_sha, head_sha, request_key, generation, state,
                       payload_ref, available_at, lease_owner, lease_until, lease_version,
                       attempts, max_attempts, last_error_code, created_at, updated_at
                FROM review_runs WHERE run_id = %s
                """,
                (run_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            return JobRecord(
                run_id=row[0],
                installation_id=row[1],
                repository_id=row[2],
                pr_number=row[3],
                action=row[4],
                trigger_type=row[5],
                base_sha=row[6],
                merge_base_sha=row[7],
                head_sha=row[8],
                request_key=row[9],
                generation=row[10],
                state=row[11],
                payload_ref=row[12] if isinstance(row[12], dict) else json.loads(row[12] or "{}"),
                available_at=row[13],
                lease_owner=row[14],
                lease_until=row[15],
                lease_version=row[16],
                attempts=row[17],
                max_attempts=row[18],
                last_error_code=row[19],
                created_at=row[20],
                updated_at=row[21],
            )

    async def replay_run(self, run_id: str) -> bool:
        await self.open()
        async with self._pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    """
                    UPDATE review_runs
                    SET state = 'queued',
                        attempts = 0,
                        last_error_code = '',
                        available_at = NOW(),
                        lease_owner = NULL,
                        lease_until = NULL,
                        updated_at = NOW()
                    WHERE run_id = %s AND state IN ('failed', 'cancelled', 'superseded')
                    """,
                    (run_id,),
                )
                return cur.rowcount == 1

    async def is_latest_generation(self, run_id: str) -> bool:
        await self.open()
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT
                    CASE
                        WHEN r.trigger_type <> 'review' THEN TRUE
                        ELSE r.generation >= (
                            SELECT COALESCE(MAX(r2.generation), 0)
                            FROM review_runs r2
                            WHERE r2.installation_id = r.installation_id
                              AND r2.repository_id = r.repository_id
                              AND r2.pr_number = r.pr_number
                              AND r2.trigger_type = 'review'
                        )
                    END
                FROM review_runs r
                WHERE r.run_id = %s
                """,
                (run_id,),
            )
            row = await cur.fetchone()
            return bool(row and row[0])

    async def queue_metrics(self) -> dict[str, Any]:
        await self.open()
        async with self._pool.connection() as conn:
            cur = await conn.execute("SELECT state, COUNT(*) FROM review_runs GROUP BY state")
            counts = {row[0]: int(row[1]) for row in await cur.fetchall()}
            cur = await conn.execute(
                "SELECT COALESCE(EXTRACT(EPOCH FROM (NOW() - MIN(created_at))), 0) FROM review_runs WHERE state = 'queued'"
            )
            oldest = float((await cur.fetchone())[0] or 0.0)
            return {"counts": counts, "oldest_queued_seconds": oldest}

    async def check_ready(self) -> bool:
        try:
            await self.open()
            async with self._pool.connection() as conn:
                await conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    async def aclose(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
