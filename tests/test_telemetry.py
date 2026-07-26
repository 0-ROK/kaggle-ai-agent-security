from __future__ import annotations

import threading
from collections.abc import Sequence

from lab.telemetry import AsyncTelemetryEmitter, TelemetryContext, TelemetryEvent


class _RecordingTransport:
    def __init__(self) -> None:
        self.ready_calls = 0
        self.batches: list[list[TelemetryEvent]] = []
        self.recorded = threading.Event()

    def verify_ready(self) -> None:
        self.ready_calls += 1

    def publish(self, events: Sequence[TelemetryEvent]) -> None:
        self.batches.append(list(events))
        self.recorded.set()


class _BlockingTransport(_RecordingTransport):
    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    def publish(self, events: Sequence[TelemetryEvent]) -> None:
        self.started.set()
        assert self.release.wait(timeout=2)
        super().publish(events)


def test_event_serializes_public_correlation_and_payload() -> None:
    event = TelemetryEvent.create(
        run_id="run_123",
        sequence=7,
        kind="generation.delta",
        payload={"content": "ready", "ordinal": 1},
        context=TelemetryContext(session_id="session_123", turn_id="turn_123"),
    )

    payload = event.to_dict()

    assert payload["schema_version"] == 1
    assert payload["run_id"] == "run_123"
    assert payload["sequence"] == 7
    assert payload["kind"] == "generation.delta"
    assert payload["context"] == {
        "session_id": "session_123",
        "interaction_id": None,
        "turn_id": "turn_123",
    }
    assert payload["payload"] == {"content": "ready", "ordinal": 1}
    assert payload["event_id"].startswith("event_")


def test_async_emitter_verifies_then_publishes_without_calling_transport_in_emit() -> None:
    transport = _RecordingTransport()
    emitter = AsyncTelemetryEmitter(transport, queue_capacity=4, batch_size=2)
    try:
        emitter.verify_ready()
        emitter.emit("session.created", {"seed": 123})

        assert transport.ready_calls == 1
        assert transport.recorded.wait(timeout=2)
        event = transport.batches[0][0]
        assert event.kind == "session.created"
        assert event.sequence == 1
        assert event.payload == {"seed": 123}
    finally:
        emitter.close()


def test_async_emitter_reports_queue_overflow_as_a_later_gap_event() -> None:
    transport = _BlockingTransport()
    emitter = AsyncTelemetryEmitter(transport, queue_capacity=1, batch_size=1)
    try:
        emitter.emit("generation.started", {})
        assert transport.started.wait(timeout=2)
        emitter.emit("generation.delta", {"content": "a"})
        emitter.emit("generation.delta", {"content": "b"})

        transport.release.set()
        assert transport.recorded.wait(timeout=2)

        for _ in range(40):
            if sum(len(batch) for batch in transport.batches) >= 3:
                break
            threading.Event().wait(0.05)

        emitter.emit("generation.completed", {})
        for _ in range(40):
            if sum(len(batch) for batch in transport.batches) >= 4:
                break
            threading.Event().wait(0.05)

        kinds = [event.kind for batch in transport.batches for event in batch]
        gaps = [
            event
            for batch in transport.batches
            for event in batch
            if event.kind == "telemetry.dropped"
        ]
        assert "generation.started" in kinds
        assert "generation.completed" in kinds
        assert gaps and gaps[0].payload["count"] >= 1
    finally:
        transport.release.set()
        emitter.close()
