from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict, defaultdict
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from .models import AskRun, AskTraceEvent

if TYPE_CHECKING:
    from .database import Database


_FORBIDDEN_TRACE_KEYS = frozenset(
    {
        "reasoning_content",
        "reasoning_delta",
        "raw_reasoning",
        "raw_thinking",
        "thinking",
        "chain_of_thought",
        "system_prompt",
        "provider_request",
        "raw_response",
        "api_key",
        "access_hash",
        "session_string",
    }
)


class EventBroker:
    """In-process SSE fan-out. Durable state remains in SQLite and is re-fetched on reconnect."""

    def __init__(self, *, latest_limit: int = 512, latest_ttl: float = 3600) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)
        self._trace_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._sequence = 0
        self._latest: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._latest_limit = latest_limit
        self._latest_ttl = latest_ttl

    async def publish(self, topic: str, event: str, data: dict[str, Any]) -> None:
        self._sequence += 1
        payload = {"id": self._sequence, "type": event, "data": data}
        self._remember(topic, payload)
        targets = self._subscribers.get(topic, set()) | self._subscribers.get("*", set())
        for queue in tuple(targets):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(payload)

    async def publish_trace(
        self,
        database: Database,
        run_id: str,
        event: str,
        data: dict[str, Any] | None = None,
        *,
        phase: str | None = None,
    ) -> dict[str, Any]:
        """Persist and fan out one public Ask activity event.

        Sequence numbers are scoped to a run and allocated under the same in-process
        lock used when an SSE subscriber takes its replay snapshot.  The transaction
        commits before broadcasting, so every observed live event can subsequently
        be replayed after a disconnect or process restart.
        """

        safe_data = _json_trace_payload(data or {})
        lock = self._trace_locks[run_id]
        async with lock:
            async with database.sessions() as session:
                run = await session.get(AskRun, run_id)
                if run is None:
                    raise LookupError("ask run not found")
                sequence = int(run.trace_sequence or 0) + 1
                resolved_phase = phase or run.phase or run.status or "queued"
                if phase is not None:
                    run.phase = phase
                run.trace_sequence = sequence
                trace = AskTraceEvent(
                    run_id=run_id,
                    sequence=sequence,
                    event_type=event,
                    phase=resolved_phase,
                    payload=safe_data,
                )
                session.add(trace)
                await session.flush()
                envelope = _trace_envelope(trace)
                await session.commit()
            self._fan_out(run_id, envelope)
            return envelope

    async def replay_trace(
        self,
        database: Database,
        run_id: str,
        *,
        after: int = 0,
        through: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return durable Ask events in ascending per-run sequence order."""

        async with database.sessions() as session:
            run = await session.get(AskRun, run_id)
            if run is None:
                raise LookupError("ask run not found")
            statement = select(AskTraceEvent).where(
                AskTraceEvent.run_id == run_id,
                AskTraceEvent.sequence > max(0, after),
            )
            if through is not None:
                statement = statement.where(AskTraceEvent.sequence <= through)
            traces = list(
                (await session.scalars(statement.order_by(AskTraceEvent.sequence))).all()
            )
        return [_trace_envelope(trace) for trace in traces]

    async def subscribe_trace(
        self,
        database: Database,
        run_id: str,
        *,
        after: int = 0,
    ) -> AsyncIterator[str]:
        """Replay events after ``after`` and continue with a gap-free live stream."""

        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        lock = self._trace_locks[run_id]
        async with lock:
            # Register while publishers are excluded, then read committed history.
            # This ordering cannot miss an event: later publishes enter the queue.
            self._subscribers[run_id].add(queue)
            try:
                replay = await self.replay_trace(database, run_id, after=after)
            except Exception:
                self._subscribers[run_id].discard(queue)
                raise

        last_sequence = max(0, after)
        try:
            if not replay:
                # A comment establishes the SSE response without inventing a durable
                # sequence number that could interfere with cursor recovery.
                yield ": connected\n\n"
            for envelope in replay:
                sequence = int(envelope["seq"])
                if sequence <= last_sequence:
                    continue
                yield _format_sse(envelope, sequence)
                last_sequence = sequence
            while True:
                try:
                    envelope = await asyncio.wait_for(queue.get(), timeout=20)
                    if envelope.get("run_id") != run_id or "seq" not in envelope:
                        # Legacy/non-durable events may share the same topic.  The Ask
                        # trace endpoint intentionally exposes only replayable events.
                        continue
                    sequence = int(envelope["seq"])
                    if sequence <= last_sequence:
                        continue
                    if sequence > last_sequence + 1:
                        # A bounded subscriber queue may drop events under backpressure.
                        # Re-read the missing interval instead of silently creating a gap.
                        missing = await self.replay_trace(
                            database,
                            run_id,
                            after=last_sequence,
                            through=sequence,
                        )
                        for recovered in missing:
                            recovered_sequence = int(recovered["seq"])
                            if recovered_sequence <= last_sequence:
                                continue
                            yield _format_sse(recovered, recovered_sequence)
                            last_sequence = recovered_sequence
                        continue
                    yield _format_sse(envelope, sequence)
                    last_sequence = sequence
                except TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            self._subscribers[run_id].discard(queue)

    async def subscribe(self, topic: str) -> AsyncIterator[str]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self._subscribers[topic].add(queue)
        try:
            self._prune_latest()
            stored = self._latest.get(topic)
            snapshot = stored[1] if stored else None
            if snapshot:
                yield _format_sse(snapshot, int(snapshot["id"]))
            else:
                yield "data: {\"type\":\"connected\",\"data\":{}}\n\n"
            while True:
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=20)
                    identifier = int(payload.get("id", payload.get("seq", 0)))
                    yield _format_sse(payload, identifier)
                except TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            self._subscribers[topic].discard(queue)

    def topic_sequence(self, topic: str) -> int:
        self._prune_latest()
        stored = self._latest.get(topic)
        return int(stored[1]["id"]) if stored else 0

    def seed(
        self,
        topic: str,
        event: str,
        data: dict[str, Any],
        *,
        expected_sequence: int | None = None,
    ) -> bool:
        """Set a synchronous snapshot so an SSE subscriber cannot miss terminal state."""
        current = self.topic_sequence(topic)
        if expected_sequence is not None and current != expected_sequence:
            return False
        self._sequence += 1
        self._remember(topic, {"id": self._sequence, "type": event, "data": data})
        return True

    def _remember(self, topic: str, payload: dict[str, Any]) -> None:
        self._latest.pop(topic, None)
        self._latest[topic] = (time.monotonic(), payload)
        self._prune_latest()

    def _prune_latest(self) -> None:
        if self._latest_ttl <= 0:
            # Zero/non-positive TTL means snapshots expire immediately. Avoid
            # relying on clock resolution for the comparison: Windows
            # monotonic() can return identical values across publishes in the
            # same tick, which made the stored_at >= cutoff check miss.
            self._latest.clear()
            return
        cutoff = time.monotonic() - self._latest_ttl
        for topic, (stored_at, _payload) in list(self._latest.items()):
            if stored_at >= cutoff:
                continue
            self._latest.pop(topic, None)
        while len(self._latest) > self._latest_limit:
            self._latest.popitem(last=False)

    def _fan_out(self, topic: str, payload: dict[str, Any]) -> None:
        targets = self._subscribers.get(topic, set()) | self._subscribers.get("*", set())
        for queue in tuple(targets):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(payload)


def _trace_envelope(trace: AskTraceEvent) -> dict[str, Any]:
    return {
        "v": 1,
        "run_id": trace.run_id,
        "seq": trace.sequence,
        "type": trace.event_type,
        "phase": trace.phase,
        "at": trace.created_at.isoformat(),
        "data": dict(trace.payload or {}),
    }


def _format_sse(payload: dict[str, Any], identifier: int) -> str:
    return (
        f"id: {identifier}\n"
        f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"
    )


def _json_trace_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Validate that public trace data is JSON and contains no private model state."""

    def inspect(value: Any, path: str) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                normalized = str(key).strip().lower()
                if normalized in _FORBIDDEN_TRACE_KEYS:
                    raise ValueError(f"private field is not allowed in Ask trace: {path}{key}")
                inspect(item, f"{path}{key}.")
        elif isinstance(value, list):
            for index, item in enumerate(value):
                inspect(item, f"{path}{index}.")

    inspect(data, "")
    # Round-tripping prevents ORM JSON serialization from accepting custom objects
    # whose string representation could inadvertently contain credentials.
    return json.loads(json.dumps(data, ensure_ascii=False, allow_nan=False))
