from __future__ import annotations

import asyncio
import os
import signal
import socket
import uuid
from typing import Awaitable, Callable

from pr_review_agent.app_context import AppContext
from pr_review_agent.config import get_settings
from pr_review_agent.jobs import Lease, RunResult

JobExecutor = Callable[[Lease], Awaitable[RunResult]]


class ReviewWorker:
    def __init__(
        self,
        context: AppContext,
        *,
        worker_id: str | None = None,
        lease_seconds: int = 60,
        heartbeat_seconds: float = 20.0,
        poll_interval_seconds: float = 0.5,
        max_per_installation: int = 2,
        executor: JobExecutor | None = None,
    ) -> None:
        self.context = context
        self.worker_id = worker_id or f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.lease_seconds = lease_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self.max_per_installation = max_per_installation
        self._executor = executor
        self._stop_event = asyncio.Event()

    def stop(self) -> None:
        self._stop_event.set()

    async def run_once(self) -> bool:
        lease = await self.context.job_store.claim(
            self.worker_id,
            lease_seconds=self.lease_seconds,
            max_per_installation=self.max_per_installation,
        )
        if lease is None:
            return False

        heartbeat_stop = asyncio.Event()

        async def _heartbeat_loop() -> None:
            while not heartbeat_stop.is_set():
                try:
                    await asyncio.wait_for(heartbeat_stop.wait(), timeout=self.heartbeat_seconds)
                except asyncio.TimeoutError:
                    alive = await self.context.job_store.heartbeat(lease, lease_seconds=self.lease_seconds)
                    if not alive:
                        self.context.logger.warning("Lost lease during heartbeat run_id=%s", lease.run_id)
                        return

        hb_task = asyncio.create_task(_heartbeat_loop())
        try:
            executor = self._executor or self._execute_lease
            result = await executor(lease)
        except TimeoutError:
            result = RunResult(status="retry", error_code="timeout")
        except Exception as exc:
            error_code = type(exc).__name__.lower()
            self.context.logger.exception("Worker job failed run_id=%s error_code=%s", lease.run_id, error_code)
            retry_after = getattr(exc, "retry_after_seconds", None)
            result = RunResult(status="retry", error_code=error_code, retry_after_seconds=retry_after)
        finally:
            heartbeat_stop.set()
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass

        committed = await self.context.job_store.finish(lease, result)
        if not committed:
            self.context.logger.warning("Stale worker completion rejected run_id=%s lease_version=%s", lease.run_id, lease.lease_version)
        return True

    async def _execute_lease(self, lease: Lease) -> RunResult:
        if not await self.context.job_store.is_latest_generation(lease.run_id):
            return RunResult(status="superseded", error_code="stale_generation")
        if lease.trigger_type == "review":
            return await self.context.execute_review_lease(lease)
        if lease.trigger_type == "rerun":
            return await self.context.execute_rerun_lease(lease)
        if lease.trigger_type == "answer":
            return await self.context.execute_answer_lease(lease)
        return RunResult(status="failed", error_code="unsupported_trigger")

    async def run_forever(self) -> None:
        self.context.logger.info("Starting review worker id=%s", self.worker_id)
        try:
            while not self._stop_event.is_set():
                did_work = await self.run_once()
                if not did_work:
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=self.poll_interval_seconds)
                    except asyncio.TimeoutError:
                        continue
        finally:
            await self.context.close()


async def _amain() -> None:
    settings = get_settings()
    if not settings.database_url:
        raise RuntimeError("DATABASE_URL is required to run pr_review_agent.worker")
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    from pr_review_agent.findings import PostgresFindingStore
    from pr_review_agent.jobs import PostgresJobStore
    from pr_review_agent.publication import PostgresPublicationStore, PostgresTaskResultStore

    ctx = AppContext(settings)
    checkpoint_pool: AsyncConnectionPool | None = None
    if isinstance(ctx.job_store, PostgresJobStore):
        await ctx.job_store.open()
        pool = ctx.job_store._pool
        pg_pub_store = PostgresPublicationStore(pool)
        ctx.publication_store = pg_pub_store
        ctx.publisher.store = pg_pub_store
        ctx.task_store = PostgresTaskResultStore(pool)
        ctx.finding_store = PostgresFindingStore(pool)
        checkpoint_pool = AsyncConnectionPool(
            settings.database_url,
            open=False,
            min_size=1,
            max_size=5,
            kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        )
        await checkpoint_pool.open()
        checkpointer = AsyncPostgresSaver(checkpoint_pool)
        await checkpointer.setup()
        ctx.checkpointer = checkpointer
        ctx.rebuild_graph()
    worker = ReviewWorker(
        ctx,
        lease_seconds=settings.worker_lease_seconds,
        heartbeat_seconds=settings.worker_heartbeat_seconds,
        max_per_installation=settings.max_concurrent_per_installation,
    )
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, worker.stop)
        except NotImplementedError:
            pass
    try:
        await worker.run_forever()
    finally:
        if checkpoint_pool is not None:
            await checkpoint_pool.close()


def main() -> None:
    asyncio.run(_amain())


if __name__ == "__main__":
    main()
