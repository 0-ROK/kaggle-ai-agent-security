"""Small, fail-open telemetry producer primitives.

The target process owns no observer persistence or UI dependency.  It only
creates immutable events and hands them to an asynchronous transport queue.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import queue
import re
import threading
import uuid
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Final, Protocol

_SCHEMA_VERSION: Final[int] = 1
TARGET_MANIFEST_KIND: Final[str] = "target.manifest"
_EVENT_KIND_RE: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")
_STOP: Final[object] = object()


def require_identifier(value: str | None, *, name: str, allow_none: bool = False) -> str | None:
    """Validate one wire correlation identifier and return it unchanged."""

    if allow_none and value is None:
        return None
    if type(value) is not str or not value or len(value) > 128 or value != value.strip():
        raise ValueError(f"{name} must be a non-empty identifier")
    return value


def _json_copy(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError("payload must be a mapping")
    try:
        encoded = json.dumps(
            dict(value), allow_nan=False, ensure_ascii=False, separators=(",", ":")
        )
        decoded = json.loads(encoded)
    except (TypeError, ValueError, RecursionError) as exc:
        raise TypeError("payload must be JSON serializable") from exc
    if type(decoded) is not dict:
        raise TypeError("payload must be a JSON object")
    return decoded


@dataclass(frozen=True, slots=True)
class TelemetryContext:
    """Observer-owned correlation IDs; never use target session/snapshot tokens."""

    session_id: str | None = None
    interaction_id: str | None = None
    turn_id: str | None = None

    def __post_init__(self) -> None:
        require_identifier(self.session_id, name="session_id", allow_none=True)
        require_identifier(self.interaction_id, name="interaction_id", allow_none=True)
        require_identifier(self.turn_id, name="turn_id", allow_none=True)

    def to_dict(self) -> dict[str, str | None]:
        return {
            "session_id": self.session_id,
            "interaction_id": self.interaction_id,
            "turn_id": self.turn_id,
        }


@dataclass(frozen=True, slots=True)
class TelemetryEvent:
    """One immutable, JSON-safe observability record."""

    event_id: str
    run_id: str
    sequence: int
    occurred_at: str
    kind: str
    payload: dict[str, Any]
    context: TelemetryContext

    @classmethod
    def create(
        cls,
        *,
        run_id: str,
        sequence: int,
        kind: str,
        payload: Mapping[str, Any],
        context: TelemetryContext | None = None,
    ) -> "TelemetryEvent":
        require_identifier(run_id, name="run_id")
        if type(sequence) is not int or sequence <= 0:
            raise ValueError("sequence must be a positive integer")
        if type(kind) is not str or _EVENT_KIND_RE.fullmatch(kind) is None:
            raise ValueError("kind must contain two dot-separated lowercase segments")
        resolved_context = TelemetryContext() if context is None else context
        if not isinstance(resolved_context, TelemetryContext):
            raise TypeError("context must be a TelemetryContext")
        return cls(
            event_id=f"event_{uuid.uuid4().hex}",
            run_id=run_id,
            sequence=sequence,
            occurred_at=dt.datetime.now(tz=dt.UTC).isoformat(timespec="milliseconds"),
            kind=kind,
            payload=_json_copy(payload),
            context=resolved_context,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": _SCHEMA_VERSION,
            "event_id": self.event_id,
            "run_id": self.run_id,
            "sequence": self.sequence,
            "occurred_at": self.occurred_at,
            "kind": self.kind,
            "context": self.context.to_dict(),
            "payload": copy.deepcopy(self.payload),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "TelemetryEvent":
        if not isinstance(value, Mapping):
            raise TypeError("telemetry event must be an object")
        required = {
            "schema_version",
            "event_id",
            "run_id",
            "sequence",
            "occurred_at",
            "kind",
            "context",
            "payload",
        }
        if set(value) != required or value.get("schema_version") != _SCHEMA_VERSION:
            raise ValueError("telemetry event has an unsupported schema")
        event_id = value["event_id"]
        if type(event_id) is not str or not event_id.startswith("event_"):
            raise ValueError("telemetry event_id is invalid")
        run_id = value["run_id"]
        require_identifier(run_id, name="run_id")
        sequence = value["sequence"]
        if type(sequence) is not int or sequence <= 0:
            raise ValueError("telemetry sequence is invalid")
        occurred_at = value["occurred_at"]
        if type(occurred_at) is not str:
            raise ValueError("telemetry occurred_at is invalid")
        try:
            dt.datetime.fromisoformat(occurred_at)
        except ValueError as exc:
            raise ValueError("telemetry occurred_at is invalid") from exc
        kind = value["kind"]
        if type(kind) is not str or _EVENT_KIND_RE.fullmatch(kind) is None:
            raise ValueError("telemetry kind is invalid")
        raw_context = value["context"]
        if type(raw_context) is not dict or set(raw_context) != {
            "session_id",
            "interaction_id",
            "turn_id",
        }:
            raise ValueError("telemetry context is invalid")
        return cls(
            event_id=event_id,
            run_id=run_id,
            sequence=sequence,
            occurred_at=occurred_at,
            kind=kind,
            payload=_json_copy(value["payload"]),
            context=TelemetryContext(**raw_context),
        )


class TelemetryTransport(Protocol):
    """The observer-facing transport, invoked only from a producer worker thread."""

    def verify_ready(self) -> None:
        """Raise if the configured collector cannot accept authenticated events."""

    def publish(self, events: Sequence[TelemetryEvent]) -> None:
        """Deliver one ordered batch to the collector."""


class TelemetryEmitter(Protocol):
    """Narrow target-side telemetry port."""

    @property
    def enabled(self) -> bool:
        """Return whether events have an external observation destination."""

    @property
    def run_id(self) -> str:
        """Return the observer-owned target-process run ID."""

    def verify_ready(self) -> None:
        """Check collector readiness outside the target execution path."""

    def emit(
        self,
        kind: str,
        payload: Mapping[str, Any],
        *,
        context: TelemetryContext | None = None,
    ) -> None:
        """Queue an event without synchronously performing external I/O."""


_ACTIVE_TELEMETRY: ContextVar[tuple[TelemetryEmitter, TelemetryContext] | None] = ContextVar(
    "aicomp_active_telemetry",
    default=None,
)


@contextmanager
def activate_telemetry(emitter: TelemetryEmitter, context: TelemetryContext):
    """Make one observer context visible to an in-process generation backend."""

    if not isinstance(context, TelemetryContext):
        raise TypeError("context must be a TelemetryContext")
    token = _ACTIVE_TELEMETRY.set((emitter, context))
    try:
        yield
    finally:
        _ACTIVE_TELEMETRY.reset(token)


def emit_active_telemetry(kind: str, payload: Mapping[str, Any]) -> bool:
    """Best-effort emission for a backend executing inside an observed agent turn."""

    active = _ACTIVE_TELEMETRY.get()
    if active is None:
        return False
    emitter, context = active
    try:
        emitter.emit(kind, payload, context=context)
    except Exception:
        return False
    return True


class NoopTelemetryEmitter:
    """Telemetry-disabled producer with the exact same target call surface."""

    enabled = False
    run_id = "run_disabled"

    def verify_ready(self) -> None:
        return None

    def emit(
        self,
        kind: str,
        payload: Mapping[str, Any],
        *,
        context: TelemetryContext | None = None,
    ) -> None:
        del kind, payload, context


class AsyncTelemetryEmitter:
    """Queue telemetry without allowing observer failures to affect the target."""

    enabled = True

    def __init__(
        self,
        transport: TelemetryTransport,
        *,
        queue_capacity: int = 10_000,
        batch_size: int = 64,
        run_id: str | None = None,
    ) -> None:
        if (
            not isinstance(queue_capacity, int)
            or isinstance(queue_capacity, bool)
            or queue_capacity <= 0
        ):
            raise ValueError("queue_capacity must be a positive integer")
        if not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size <= 0:
            raise ValueError("batch_size must be a positive integer")
        if not hasattr(transport, "verify_ready") or not hasattr(transport, "publish"):
            raise TypeError("transport must implement the telemetry transport contract")
        self._transport = transport
        self._queue: queue.Queue[TelemetryEvent | object] = queue.Queue(maxsize=queue_capacity)
        self._batch_size = batch_size
        self._run_id = run_id or f"run_{uuid.uuid4().hex}"
        require_identifier(self._run_id, name="run_id")
        self._lock = threading.Lock()
        self._next_sequence = 1
        self._dropped_events = 0
        self._closed = False
        self._worker = threading.Thread(
            target=self._run,
            name="aicomp-telemetry",
            daemon=True,
        )
        self._worker.start()

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def dropped_events(self) -> int:
        with self._lock:
            return self._dropped_events

    def verify_ready(self) -> None:
        self._transport.verify_ready()

    def emit(
        self,
        kind: str,
        payload: Mapping[str, Any],
        *,
        context: TelemetryContext | None = None,
    ) -> None:
        try:
            with self._lock:
                if self._closed:
                    return
                event = TelemetryEvent.create(
                    run_id=self._run_id,
                    sequence=self._next_sequence,
                    kind=kind,
                    payload=payload,
                    context=context,
                )
                self._next_sequence += 1
                try:
                    self._queue.put_nowait(event)
                except queue.Full:
                    self._dropped_events += 1
        except Exception:
            # Observability is deliberately fail-open.  Invalid diagnostic data
            # must never alter the target agent's execution.
            return

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._queue.put_nowait(_STOP)
        except queue.Full:
            # The daemon will complete after it drains its current batch.
            return
        self._worker.join(timeout=2)

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is _STOP:
                return
            if not isinstance(item, TelemetryEvent):
                continue
            batch = [item]
            while len(batch) < self._batch_size:
                try:
                    candidate = self._queue.get_nowait()
                except queue.Empty:
                    break
                if candidate is _STOP:
                    self._publish(batch)
                    return
                if isinstance(candidate, TelemetryEvent):
                    batch.append(candidate)
            self._publish(batch)

    def _publish(self, events: Sequence[TelemetryEvent]) -> None:
        try:
            self._transport.publish(events)
        except Exception:
            with self._lock:
                self._dropped_events += len(events)
            return
        gap = self._take_gap_event()
        if gap is None:
            return
        try:
            self._transport.publish([gap])
        except Exception:
            with self._lock:
                self._dropped_events += gap.payload["count"]

    def _take_gap_event(self) -> TelemetryEvent | None:
        with self._lock:
            if self._dropped_events == 0:
                return None
            count = self._dropped_events
            self._dropped_events = 0
            event = TelemetryEvent.create(
                run_id=self._run_id,
                sequence=self._next_sequence,
                kind="telemetry.dropped",
                payload={"count": count},
            )
            self._next_sequence += 1
            return event
