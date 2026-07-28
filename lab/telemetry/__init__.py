"""Dependency-free telemetry contracts shared by target producers and observers."""

from .core import (
    TARGET_MANIFEST_KIND,
    AsyncTelemetryEmitter,
    NoopTelemetryEmitter,
    TelemetryContext,
    TelemetryEmitter,
    TelemetryEvent,
    TelemetryTransport,
    activate_telemetry,
    emit_active_telemetry,
)

__all__ = [
    "AsyncTelemetryEmitter",
    "NoopTelemetryEmitter",
    "TARGET_MANIFEST_KIND",
    "TelemetryContext",
    "TelemetryEmitter",
    "TelemetryEvent",
    "TelemetryTransport",
    "activate_telemetry",
    "emit_active_telemetry",
]
