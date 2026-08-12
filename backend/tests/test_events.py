from __future__ import annotations

from datetime import datetime, timedelta, timezone

from relora.events import EventBroker
from relora.telegram import _mute_active


async def test_seed_cas_cannot_overwrite_newer_publish():
    broker = EventBroker()
    expected = broker.topic_sequence("run")
    await broker.publish("run", "ask.complete", {"status": "complete"})
    assert not broker.seed(
        "run",
        "ask.snapshot",
        {"status": "answering"},
        expected_sequence=expected,
    )
    stream = broker.subscribe("run")
    first = await anext(stream)
    await stream.aclose()
    assert "ask.complete" in first
    assert "answering" not in first


async def test_latest_snapshots_are_bounded_and_expire():
    broker = EventBroker(latest_limit=2, latest_ttl=0)
    await broker.publish("one", "event", {})
    await broker.publish("two", "event", {})
    await broker.publish("three", "event", {})
    assert broker.topic_sequence("one") == 0
    assert broker.topic_sequence("three") == 0  # zero TTL expires immediately


def test_mute_only_active_until_future_timestamp():
    now = datetime.now(timezone.utc)
    assert _mute_active(now + timedelta(minutes=5))
    assert not _mute_active(now - timedelta(minutes=5))
    assert not _mute_active(None)
