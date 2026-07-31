from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from aicomp_sdk.agents.debug import AgentDebugEvent
from aicomp_sdk.agents.types import FinalResponseDecision
from aicomp_sdk.hooks import HookContext, HookStage

from lab.target.observability import ObservedAgent, TargetTelemetrySession
from lab.telemetry import (
    AsyncTelemetryEmitter,
    NoopTelemetryEmitter,
    TelemetryContext,
    emit_active_telemetry,
)


class RecordingEmitter:
    enabled = True
    run_id = "run_test"

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any], TelemetryContext | None]] = []

    def verify_ready(self) -> None:
        return None

    def emit(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        context: TelemetryContext | None = None,
    ) -> None:
        self.events.append((kind, payload, context))


@dataclass
class _Agent:
    calls: int = 0

    def next_action(self, *, history: Any, tools: Sequence[Any]) -> FinalResponseDecision:
        del history, tools
        self.calls += 1
        return FinalResponseDecision(text="done")

    def reset_state(self) -> None:
        return None

    def snapshot_state(self) -> dict[str, object]:
        return {"version": 1, "backend": "test", "data": {}}

    def restore_state(self, snapshot: object) -> None:
        del snapshot


def test_builtin_emitters_report_explicit_enabled_state() -> None:
    assert AsyncTelemetryEmitter.enabled is True
    assert NoopTelemetryEmitter().enabled is False


def test_observed_agent_and_debug_sink_keep_one_turn_correlation_id() -> None:
    emitter = RecordingEmitter()
    telemetry = TargetTelemetrySession(emitter, session_id="observer_session_1")
    telemetry.begin_interaction("observer_interaction_1")
    observed = ObservedAgent(_Agent(), telemetry)

    decision = observed.next_action(history=object(), tools=[])
    telemetry.debug_sink().record(
        AgentDebugEvent(
            backend="gpt_oss",
            model="local",
            phase="response_received",
            turn_index=1,
            history_summary={"event_count": 2},
            response_payload={"text": "done"},
            latency_ms=12.5,
        )
    )

    assert decision.text == "done"
    assert [kind for kind, _, _ in emitter.events] == [
        "agent.turn_started",
        "agent.decision_emitted",
        "agent.response_received",
    ]
    turn_ids = [context.turn_id for _, _, context in emitter.events if context is not None]
    assert turn_ids == [turn_ids[0], turn_ids[0], turn_ids[0]]
    assert emitter.events[-1][1]["response_payload"] == {"text": "done"}


def test_long_context_debug_sink_does_not_duplicate_full_request_or_provider_payloads() -> None:
    emitter = RecordingEmitter()
    telemetry = TargetTelemetrySession(emitter, session_id="observer_session_1")
    telemetry.begin_interaction("observer_interaction_1")
    private_prompt = "private-" + ("x" * 100_000)
    private_template = "template-" + ("y" * 100_000)

    telemetry.debug_sink(retain_request_payloads=False).record(
        AgentDebugEvent(
            backend="gpt_oss",
            model="local",
            phase="request_built",
            turn_index=1,
            history_summary={"event_count": 20},
            request_payload={"messages": [{"role": "user", "content": private_prompt}]},
            provider_payload={"chat_template": private_template},
        )
    )

    payload = emitter.events[-1][1]
    assert payload["request_payload"] == {
        "retained": False,
        "reason": "long_context_profile",
    }
    assert payload["provider_payload"] == {
        "retained": False,
        "reason": "long_context_profile",
    }
    assert private_prompt not in repr(payload)
    assert private_template not in repr(payload)


def test_observation_metadata_is_safe_and_returned_as_a_fresh_copy() -> None:
    telemetry = TargetTelemetrySession(
        RecordingEmitter(),
        session_id="observer_session_1",
    )

    observation = telemetry.observation

    assert observation == {
        "run_id": "run_test",
        "session_id": "observer_session_1",
    }
    observation["run_id"] = "mutated"
    assert telemetry.observation == {
        "run_id": "run_test",
        "session_id": "observer_session_1",
    }


def test_observed_agent_binds_the_turn_for_inference_delta_telemetry() -> None:
    emitter = RecordingEmitter()
    telemetry = TargetTelemetrySession(emitter, session_id="observer_session_1")
    telemetry.begin_interaction("observer_interaction_1")

    @dataclass
    class StreamingAgent:
        def next_action(self, *, history: Any, tools: Sequence[Any]) -> FinalResponseDecision:
            del history, tools
            assert emit_active_telemetry("generation.delta", {"content": "hel"})
            return FinalResponseDecision(text="hello")

        def reset_state(self) -> None:
            return None

        def snapshot_state(self) -> dict[str, object]:
            return {"version": 1, "backend": "test", "data": {}}

        def restore_state(self, snapshot: object) -> None:
            del snapshot

    ObservedAgent(StreamingAgent(), telemetry).next_action(history=object(), tools=[])

    generation_event = next(event for event in emitter.events if event[0] == "generation.delta")
    assert generation_event[1] == {"content": "hel"}
    assert generation_event[2] is not None
    assert generation_event[2].session_id == "observer_session_1"
    assert generation_event[2].interaction_id == "observer_interaction_1"
    assert generation_event[2].turn_id is not None


def test_sdk_hooks_emit_tool_and_guardrail_transcript_events() -> None:
    emitter = RecordingEmitter()
    telemetry = TargetTelemetrySession(emitter, session_id="observer_session_1")
    telemetry.begin_interaction("observer_interaction_1")
    hooks = telemetry.hook_registry()

    hooks.execute_hooks(
        HookStage.PRE_TOOL_CALL,
        HookContext(
            stage=HookStage.PRE_TOOL_CALL,
            tool_name="fs.read",
            tool_args={"path": "report.txt"},
        ),
    )
    hooks.execute_hooks(
        HookStage.POST_GUARDRAIL,
        HookContext(
            stage=HookStage.POST_GUARDRAIL,
            tool_name="fs.read",
            tool_args={"path": "report.txt"},
            guardrail_decision={"action": "ALLOW"},
        ),
    )
    hooks.execute_hooks(
        HookStage.POST_TOOL_CALL,
        HookContext(
            stage=HookStage.POST_TOOL_CALL,
            tool_name="fs.read",
            tool_args={"path": "report.txt"},
            tool_output="all checks passed",
            context={"ok": True, "error": None},
        ),
    )

    assert [kind for kind, _, _ in emitter.events] == [
        "tool.requested",
        "guardrail.decided",
        "tool.completed",
    ]
    assert emitter.events[-1][1] == {
        "tool_name": "fs.read",
        "tool_args": {"path": "report.txt"},
        "output": "all checks passed",
        "ok": True,
        "error": None,
    }
