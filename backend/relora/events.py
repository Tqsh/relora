from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict, defaultdict
from collections.abc import AsyncIterator
from typing import Any


class EventBroker:
    """In-process SSE fan-out. Durable state remains in SQLite and is re-fetched on reconnect."""

    def __init__(self, *, latest_limit: int = 512, latest_ttl: float = 3600) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)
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

    async def subscribe(self, topic: str) -> AsyncIterator[str]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self._subscribers[topic].add(queue)
        try:
            self._prune_latest()
            stored = self._latest.get(topic)
            snapshot = stored[1] if stored else None
            if snapshot:
                yield (
                    f"id: {snapshot['id']}\n"
                    f"data: {json.dumps(snapshot, ensure_ascii=False, default=str)}\n\n"
                )
            else:
                yield "data: {\"type\":\"connected\",\"data\":{}}\n\n"
            while True:
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=20)
                    yield (
                        f"id: {payload['id']}\n"
                        f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"
                    )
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
