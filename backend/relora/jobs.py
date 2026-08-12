from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select

from .database import Database
from .models import Job


JobHandler = Callable[[dict[str, Any]], Awaitable[None]]


class DurableJobRunner:
    """Small persistent queue with crash recovery and bounded exponential retry."""

    def __init__(self, database: Database, *, interval: float = 0.2) -> None:
        self.database = database
        self.interval = interval
        self.handlers: dict[str, JobHandler] = {}
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._stopping = False

    def register(self, kind: str, handler: JobHandler) -> None:
        self.handlers[kind] = handler

    async def start(self) -> None:
        async with self.database.sessions() as session:
            stale = list(
                (
                    await session.scalars(
                        select(Job).where(Job.status == "running")
                    )
                ).all()
            )
            for item in stale:
                item.status = "queued"
                item.locked_at = None
            await session.commit()
        self._stopping = False
        self._task = asyncio.create_task(self._run(), name="relora-job-runner")

    async def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def enqueue(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        job_id: str | None = None,
        rerun_complete: bool = False,
    ) -> str:
        identifier = job_id or uuid.uuid4().hex
        async with self.database.sessions() as session:
            existing = await session.get(Job, identifier)
            if existing is None:
                session.add(Job(id=identifier, kind=kind, payload=payload, status="queued"))
                await session.commit()
            elif rerun_complete and existing.status in {"complete", "failed"}:
                existing.status = "queued"
                existing.payload = payload
                existing.error = None
                existing.attempts = 0
                existing.run_after = datetime.now(timezone.utc)
                await session.commit()
        self._wake.set()
        return identifier

    async def run_once(self) -> bool:
        now = datetime.now(timezone.utc)
        async with self.database.sessions() as session:
            job = await session.scalar(
                select(Job)
                .where(Job.status == "queued", Job.run_after <= now)
                .order_by(Job.run_after, Job.created_at)
                .limit(1)
            )
            if job is None:
                return False
            job.status = "running"
            job.locked_at = now
            job.attempts += 1
            await session.commit()
            kind, payload, job_id = job.kind, dict(job.payload), job.id
        handler = self.handlers.get(kind)
        try:
            if handler is None:
                raise RuntimeError(f"No handler registered for job kind {kind}")
            await handler(payload)
        except Exception as exc:
            async with self.database.sessions() as session:
                job = await session.get(Job, job_id)
                if job:
                    job.error = f"{type(exc).__name__}: job failed"
                    if job.attempts >= job.max_attempts:
                        job.status = "failed"
                    else:
                        job.status = "queued"
                        job.run_after = datetime.now(timezone.utc) + timedelta(
                            seconds=min(300, 2 ** job.attempts)
                        )
                    await session.commit()
            return True
        async with self.database.sessions() as session:
            job = await session.get(Job, job_id)
            if job:
                job.status = "complete"
                job.error = None
                await session.commit()
        return True

    async def _run(self) -> None:
        while not self._stopping:
            processed = await self.run_once()
            if processed:
                continue
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.interval)
            except TimeoutError:
                pass
