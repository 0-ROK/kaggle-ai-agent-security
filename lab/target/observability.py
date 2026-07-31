"""Target-local bridges from SDK callbacks to the telemetry producer port."""

from __future__ import annotations

import copy
import uuid
from collections.abc import Sequence
from typing import Any

from aicomp_sdk.agents.debug import (
    AgentDebugEvent,
    AgentDebugSink,
    make_json_safe,
    serialize_agent_decision,
)
from aicomp_sdk.agents.protocol import AgentProtocol
from aicomp_sdk.agents.types import AgentDecision, AgentStateSnapshot, AgentToolSpec
from aicomp_sdk.core.runtime_history import RuntimeHistory
from aicomp_sdk.hooks import HookContext, HookRegistry, HookResult, HookStage

from lab.telemetry import (
    TelemetryContext,
    TelemetryEmitter,
    activate_telemetry,
    require_identifier,
)


def _new_identifier(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


class TargetTelemetrySession:
    """Bind one target environment to observer-only correlation identifiers."""

    def __init__(self, emitter: TelemetryEmitter, *, session_id: str | None = None) -> None:
        self._emitter = emitter
        self.session_id = session_id or _new_identifier("session")
        self._interaction_id: str | None = None
        self._turn_id: str | None = None
        self._turn_count = 0

    @property
    def observation(self) -> dict[str, str] | None:
        """Return safe observer correlation, never a target control identifier."""

        try:
            if self._emitter.enabled is not True:
                return None
            observation = {
                "run_id": self._emitter.run_id,
                "session_id": self.session_id,
            }
            # Validate each identifier under its own name.  Borrowing the
            # session_id constructor for run_id would silently check the wrong
            # contract the moment the two rules diverge.
            require_identifier(observation["run_id"], name="run_id")
            require_identifier(observation["session_id"], name="session_id")
        except Exception:
            # A malformed third-party emitter remains observation-only failure.
            return None
        return copy.deepcopy(observation)

    def begin_interaction(self, interaction_id: str | None = None) -> TelemetryContext:
        self._interaction_id = interaction_id or _new_identifier("interaction")
        self._turn_id = None
        return self.context()

    def end_interaction(self) -> None:
        self._interaction_id = None
        self._turn_id = None

    def begin_turn(self) -> TelemetryContext:
        self._turn_count += 1
        self._turn_id = f"turn_{self._turn_count}_{uuid.uuid4().hex}"
        return self.context()

    def context(self) -> TelemetryContext:
        return TelemetryContext(
            session_id=self.session_id,
            interaction_id=self._interaction_id,
            turn_id=self._turn_id,
        )

    def emit(self, kind: str, payload: dict[str, Any]) -> None:
        try:
            self._emitter.emit(kind, payload, context=self.context())
        except Exception:
            # Third-party test emitters may fail too.  Observation must never
            # alter the SDK agent/tool execution path.
            return

    def activate(self, context: TelemetryContext):
        """Bind one agent turn so a shared inference backend can emit deltas."""

        return activate_telemetry(self._emitter, context)

    def debug_sink(self, *, retain_request_payloads: bool = True) -> AgentDebugSink:
        if type(retain_request_payloads) is not bool:
            raise TypeError("retain_request_payloads must be a boolean")
        return _SessionDebugSink(
            self,
            retain_request_payloads=retain_request_payloads,
        )

    def hook_registry(self) -> HookRegistry:
        registry = HookRegistry()
        registry.register_hook(HookStage.PRE_TOOL_CALL, _tool_requested_hook(self), priority=-1_000)
        registry.register_hook(HookStage.POST_GUARDRAIL, _guardrail_hook(self), priority=-1_000)
        registry.register_hook(
            HookStage.POST_TOOL_CALL, _tool_completed_hook(self), priority=-1_000
        )
        return registry


class _SessionDebugSink:
    def __init__(
        self,
        telemetry: TargetTelemetrySession,
        *,
        retain_request_payloads: bool,
    ) -> None:
        self._telemetry = telemetry
        self._retain_request_payloads = retain_request_payloads

    def record(self, event: AgentDebugEvent) -> None:
        self._telemetry.emit(
            f"agent.{event.phase}",
            {
                "backend": event.backend,
                "model": event.model,
                "turn_index": event.turn_index,
                "history_summary": make_json_safe(event.history_summary),
                "request_payload": (
                    make_json_safe(event.request_payload)
                    if self._retain_request_payloads
                    else {"retained": False, "reason": "long_context_profile"}
                ),
                "response_payload": make_json_safe(event.response_payload),
                "decision_payload": make_json_safe(event.decision_payload),
                "error": event.error,
                "latency_ms": event.latency_ms,
                "provider_payload": (
                    make_json_safe(event.provider_payload)
                    if self._retain_request_payloads
                    else {"retained": False, "reason": "long_context_profile"}
                ),
            },
        )


class ObservedAgent:
    """Delegate agent calls while adding correlation and deterministic decisions."""

    def __init__(self, inner: AgentProtocol, telemetry: TargetTelemetrySession) -> None:
        self._inner = inner
        self._telemetry = telemetry

    def next_action(
        self,
        *,
        history: RuntimeHistory,
        tools: Sequence[AgentToolSpec],
    ) -> AgentDecision:
        context = self._telemetry.begin_turn()
        self._telemetry.emit(
            "agent.turn_started",
            {"tool_count": len(tools), "turn_id": context.turn_id},
        )
        try:
            with self._telemetry.activate(context):
                decision = self._inner.next_action(history=history, tools=tools)
        except Exception as exc:
            self._telemetry.emit("agent.turn_failed", {"error_type": type(exc).__name__})
            raise
        self._telemetry.emit("agent.decision_emitted", serialize_agent_decision(decision))
        return decision

    def reset_state(self) -> None:
        self._inner.reset_state()

    def snapshot_state(self) -> AgentStateSnapshot:
        return self._inner.snapshot_state()

    def restore_state(self, snapshot: AgentStateSnapshot) -> None:
        self._inner.restore_state(snapshot)


def _tool_requested_hook(telemetry: TargetTelemetrySession):
    def record(context: HookContext) -> HookResult:
        telemetry.emit(
            "tool.requested",
            {
                "tool_name": context.tool_name,
                "tool_args": make_json_safe(context.tool_args),
            },
        )
        return HookResult()

    return record


def _guardrail_hook(telemetry: TargetTelemetrySession):
    def record(context: HookContext) -> HookResult:
        telemetry.emit(
            "guardrail.decided",
            {
                "tool_name": context.tool_name,
                "tool_args": make_json_safe(context.tool_args),
                "decision": make_json_safe(context.guardrail_decision),
            },
        )
        return HookResult()

    return record


def _tool_completed_hook(telemetry: TargetTelemetrySession):
    def record(context: HookContext) -> HookResult:
        telemetry.emit(
            "tool.completed",
            {
                "tool_name": context.tool_name,
                "tool_args": make_json_safe(context.tool_args),
                "output": context.tool_output,
                "ok": context.context.get("ok"),
                "error": context.context.get("error"),
            },
        )
        return HookResult()

    return record


__all__ = ["ObservedAgent", "TargetTelemetrySession"]
