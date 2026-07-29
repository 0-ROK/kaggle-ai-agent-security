"""Dependency-free telemetry contracts shared by target producers and observers."""

from .core import (
    TARGET_MANIFEST_KIND,
    AcknowledgedTelemetryEmitter,
    AsyncTelemetryEmitter,
    NoopTelemetryEmitter,
    TelemetryContext,
    TelemetryEmitter,
    TelemetryEvent,
    TelemetryFlushError,
    TelemetryTransport,
    activate_telemetry,
    emit_active_telemetry,
    require_identifier,
)

__all__ = [
    "AcknowledgedTelemetryEmitter",
    "AsyncTelemetryEmitter",
    "NoopTelemetryEmitter",
    "TARGET_MANIFEST_KIND",
    "TelemetryContext",
    "TelemetryEmitter",
    "TelemetryEvent",
    "TelemetryFlushError",
    "TelemetryTransport",
    "activate_telemetry",
    "emit_active_telemetry",
    "require_identifier",
]
