from __future__ import annotations

import threading
from collections.abc import Sequence

import pytest

from lab.telemetry import (
    AsyncTelemetryEmitter,
    TelemetryContext,
    TelemetryEvent,
    TelemetryFlushError,
)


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


class _FailOnceTransport(_RecordingTransport):
    def __init__(self) -> None:
        super().__init__()
        self.failed = threading.Event()
        self.calls = 0

    def publish(self, events: Sequence[TelemetryEvent]) -> None:
        self.calls += 1
        self.batches.append(list(events))
        if self.calls == 1:
            self.failed.set()
            raise RuntimeError("synthetic collector outage")
        self.recorded.set()


class _FailingTransport(_RecordingTransport):
    def publish(self, events: Sequence[TelemetryEvent]) -> None:
        self.batches.append(list(events))
        self.recorded.set()
        raise RuntimeError("synthetic collector outage")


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


def test_required_emit_returns_an_exact_acknowledged_sequence_receipt() -> None:
    transport = _RecordingTransport()
    emitter = AsyncTelemetryEmitter(transport, queue_capacity=4, batch_size=2)
    try:
        receipt = emitter.emit_required("target.manifest", {"agent_alias": "test"})

        assert receipt == 1
        assert emitter.flush(timeout_s=1.0) == 1
        assert transport.batches[0][0].sequence == receipt
    finally:
        emitter.close()


def test_flush_waits_for_an_inflight_transport_ack_not_only_an_empty_queue() -> None:
    transport = _BlockingTransport()
    emitter = AsyncTelemetryEmitter(transport, queue_capacity=4, batch_size=1)
    completed = threading.Event()
    result: list[int] = []
    try:
        emitter.emit_required("target.manifest", {"agent_alias": "test"})
        assert transport.started.wait(timeout=2)

        def flush() -> None:
            result.append(emitter.flush(timeout_s=1.0))
            completed.set()

        waiter = threading.Thread(target=flush, daemon=True)
        waiter.start()
        assert not completed.wait(timeout=0.05)

        transport.release.set()
        assert completed.wait(timeout=2)
        waiter.join(timeout=2)
        assert result == [1]
    finally:
        transport.release.set()
        emitter.close()


def test_general_emit_stays_fail_open_while_required_emit_rejects_invalid_data() -> None:
    emitter = AsyncTelemetryEmitter(_RecordingTransport(), queue_capacity=1)
    try:
        emitter.emit("not-valid", {"ignored": object()})

        with pytest.raises((TypeError, ValueError)):
            emitter.emit_required("not-valid", {"ignored": object()})
    finally:
        emitter.close()


def test_flush_forces_a_pending_gap_ack_without_a_later_normal_event() -> None:
    transport = _FailOnceTransport()
    emitter = AsyncTelemetryEmitter(transport, queue_capacity=4, batch_size=1)
    try:
        emitter.emit("session.created", {"seed": 1})
        assert transport.failed.wait(timeout=2)

        through_sequence = emitter.flush(timeout_s=1.0)

        assert through_sequence == 2
        assert [batch[0].kind for batch in transport.batches] == [
            "session.created",
            "telemetry.dropped",
        ]
        assert transport.batches[1][0].payload == {"count": 1}
    finally:
        emitter.close()


def test_required_event_failure_cannot_be_hidden_by_an_acknowledged_gap() -> None:
    transport = _FailOnceTransport()
    emitter = AsyncTelemetryEmitter(transport, queue_capacity=4, batch_size=1)
    try:
        receipt = emitter.emit_required("target.manifest", {"agent_alias": "test"})
        assert receipt == 1
        assert transport.failed.wait(timeout=2)

        with pytest.raises(
            TelemetryFlushError,
            match="required telemetry acknowledgement failed",
        ):
            emitter.flush(timeout_s=1.0)

        for _ in range(40):
            if len(transport.batches) >= 2:
                break
            threading.Event().wait(0.05)
        assert [batch[0].kind for batch in transport.batches] == [
            "target.manifest",
            "telemetry.dropped",
        ]
    finally:
        emitter.close()


def test_flush_fails_when_the_gap_marker_cannot_be_acknowledged() -> None:
    transport = _FailingTransport()
    emitter = AsyncTelemetryEmitter(transport, queue_capacity=4, batch_size=1)
    try:
        emitter.emit("session.created", {"seed": 1})
        assert transport.recorded.wait(timeout=2)

        with pytest.raises(TelemetryFlushError):
            emitter.flush(timeout_s=1.0)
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
