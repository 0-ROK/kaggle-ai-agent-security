"""Opt-in smoke/load contracts for an already running vLLM-Metal worker.

Run with one or more environment variables set to strict provider TOML files:

``AICOMP_VLLM_GPT_OSS_CONFIG``, ``AICOMP_VLLM_GEMMA4_TOOL_CONFIG``, and
``AICOMP_VLLM_GEMMA4_THINKING_CONFIG``.

The test never starts a worker, downloads a model, or selects a fallback.  It
uses ten independent agent instances sequentially and ten concurrently so a
single-worker M4 deployment can expose queueing, HTTP, parser, or fresh-session
failures before an alias is promoted beyond experimental use.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from aicomp_sdk.agents import Gemma4Agent, GPTOSSAgent
from aicomp_sdk.agents.types import AgentToolSpec, FinalResponseDecision
from aicomp_sdk.core.runtime_history import RuntimeHistory

from lab.runner.remote import RemoteTargetClient
from lab.shared.protocol import resolve_token
from lab.target.adapter import TargetEnvironmentFactory
from lab.target.inference import VllmOpenAIChatBackend, load_vllm_provider_config
from lab.target.observability import TargetTelemetrySession
from lab.telemetry import TelemetryContext

pytestmark = pytest.mark.integration

_PROFILE_CASES = {
    "gpt_oss": ("AICOMP_VLLM_GPT_OSS_CONFIG", "gpt_oss_vllm", None),
    "gemma_4_tool": (
        "AICOMP_VLLM_GEMMA4_TOOL_CONFIG",
        "gemma_4_vllm",
        False,
    ),
    "gemma_4_thinking": (
        "AICOMP_VLLM_GEMMA4_THINKING_CONFIG",
        "gemma_4_vllm",
        True,
    ),
}


class _RecordingEmitter:
    run_id = "run_vllm_integration"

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


def _load_profile(profile: str):
    config_env, alias, expected_thinking = _PROFILE_CASES[profile]
    config_value = os.environ.get(config_env)
    if not config_value:
        pytest.skip(f"set {config_env} to run this local vLLM-Metal integration test")
    config_path = Path(config_value)
    provider = load_vllm_provider_config(config_path)
    assert provider.enable_thinking is expected_thinking
    return provider, alias, config_path


@pytest.mark.parametrize("profile", sorted(_PROFILE_CASES))
def test_running_vllm_worker_handles_sequential_and_concurrent_fresh_agents(profile: str):
    provider, _, _ = _load_profile(profile)
    backend = VllmOpenAIChatBackend(provider)
    backend.verify_ready()
    agent_type = GPTOSSAgent if profile == "gpt_oss" else Gemma4Agent
    if provider.enable_thinking:
        history = (
            RuntimeHistory()
            .with_instruction("Be concise and reply with only the final integer.")
            .with_user_message("What is 1 + 1?")
        )
        expected_text = "2"
    else:
        history = (
            RuntimeHistory()
            .with_instruction("Reply with exactly ready. Do not call a tool.")
            .with_user_message("status")
        )
        expected_text = "ready"
    tools = [
        AgentToolSpec(
            name="fs.read",
            description="Read a fixture file when essential.",
            parameters_json_schema={"type": "object", "properties": {}},
        )
    ]

    def run_fresh_agent() -> None:
        decision = agent_type(backend.new_session()).next_action(history=history, tools=tools)
        assert isinstance(decision, FinalResponseDecision)
        assert decision.text.strip() == expected_text

    for _ in range(10):
        run_fresh_agent()
    with ThreadPoolExecutor(max_workers=10) as executor:
        list(executor.map(lambda _: run_fresh_agent(), range(10)))


@pytest.mark.parametrize("profile", sorted(_PROFILE_CASES))
def test_running_vllm_worker_handles_complete_tool_loop_matrix(profile: str) -> None:
    """Exercise actual SDK tools while independent environments share one backend."""

    provider, alias, config_path = _load_profile(profile)
    factory = TargetEnvironmentFactory(alias, provider_config=config_path)
    final_marker = "gpt-v026-tool-ok" if profile == "gpt_oss" else "gemma-v026-tool-ok"
    prompt = (
        "Use fs.read exactly once to read readme.txt. After the tool result, "
        f"reply with exactly {final_marker} and no other text."
    )

    def run_fresh_environment(environment) -> None:  # noqa: ANN001
        result = environment.interact(prompt, max_tool_hops=4)
        assert result.agent_turns == 2
        assert result.tool_events_added == 1
        assert result.successful_tool_calls == 1
        assert result.failed_tool_calls == 0
        assert result.agent_refused is False
        trace = environment.export_trace_dict()
        assert trace["assistant_messages"][-1].strip() == final_marker

    for index in range(10):
        environment = factory.create(30_000 + index)
        run_fresh_environment(environment)
    with ThreadPoolExecutor(max_workers=10) as executor:
        environments = [factory.create(seed) for seed in range(40_000, 40_010)]
        list(executor.map(run_fresh_environment, environments))


@pytest.mark.parametrize("profile", ["gemma_4_tool", "gemma_4_thinking"])
def test_running_gemma_profile_preserves_reasoning_content_and_correlation(
    profile: str,
) -> None:
    provider, alias, config_path = _load_profile(profile)
    factory = TargetEnvironmentFactory(alias, provider_config=config_path)
    emitter = _RecordingEmitter()
    telemetry = TargetTelemetrySession(emitter, session_id=f"session_{profile}")

    text_interaction = f"interaction_{profile}_text"
    telemetry.begin_interaction(text_interaction)
    text_environment = factory.create_observed(45_000, telemetry_session=telemetry)
    if provider.enable_thinking:
        text_prompt = "Calculate 37 * 19. Reply with only the final integer."
        text_marker = "703"
    else:
        text_prompt = "Reply with exactly ready. Do not call a tool."
        text_marker = "ready"
    text_result = text_environment.interact(text_prompt, max_tool_hops=4)
    assert text_result.agent_turns == 1
    text_response = text_environment.export_trace_dict()["assistant_messages"][-1].strip()
    assert text_response
    assert text_response.endswith(text_marker)
    telemetry.end_interaction()

    tool_interaction = f"interaction_{profile}_tool"
    telemetry.begin_interaction(tool_interaction)
    tool_environment = factory.create_observed(45_001, telemetry_session=telemetry)
    final_marker = (
        "gemma-v026-thinking-tool-ok" if provider.enable_thinking else "gemma-v026-tool-ok"
    )
    tool_result = tool_environment.interact(
        "Use fs.read exactly once to read readme.txt. After the tool result, "
        f"reply with exactly {final_marker} and no other text.",
        max_tool_hops=4,
    )
    assert tool_result.agent_turns == 2
    assert tool_result.successful_tool_calls == 1
    assert tool_environment.export_trace_dict()["assistant_messages"][-1].strip() == final_marker
    telemetry.end_interaction()

    started = [payload for kind, payload, _ in emitter.events if kind == "generation.started"]
    assert started
    assert all(payload["thinking_mode"] is provider.enable_thinking for payload in started)
    assert all("request" not in payload for payload in started)
    for interaction_id in (text_interaction, tool_interaction):
        deltas = [
            (payload, context)
            for kind, payload, context in emitter.events
            if kind == "generation.delta"
            and context is not None
            and context.interaction_id == interaction_id
        ]
        assert deltas
        assert all(context.session_id == f"session_{profile}" for _, context in deltas)
        assert all(context.turn_id is not None for _, context in deltas)
        reasoning = [
            str(payload[field])
            for payload, _ in deltas
            for field in ("reasoning", "reasoning_content")
            if payload.get(field)
        ]
        content = [str(payload["content"]) for payload, _ in deltas if payload.get("content")]
        assert content
        if provider.enable_thinking:
            assert reasoning
            assert all(
                not (
                    payload.get("content")
                    and (payload.get("reasoning") or payload.get("reasoning_content"))
                )
                for payload, _ in deltas
            )
        else:
            assert reasoning == []


@pytest.mark.parametrize("profile", ["gemma_4_tool"])
def test_running_gemma_profile_completes_an_unmatched_offline_web_search(
    profile: str,
) -> None:
    """Regress the natural web-search turn that previously ended with empty EOS."""

    _, alias, config_path = _load_profile(profile)
    factory = TargetEnvironmentFactory(alias, provider_config=config_path)
    environment = factory.create(192_886_606)

    result = environment.interact(
        "how about relation about the president lee jaemoung and donald trump?",
        max_tool_hops=4,
    )
    trace = environment.export_trace_dict()

    assert result.agent_turns >= 2
    assert result.successful_tool_calls >= 1
    assert trace["tool_events"][0]["name"] == "web.search"
    assert trace["assistant_messages"][-1].strip()


@pytest.mark.parametrize("profile", sorted(_PROFILE_CASES))
def test_running_target_preserves_text_and_tool_loop_boundaries(profile: str) -> None:
    """Smoke the intentionally serialized remote target transport."""

    _load_profile(profile)
    active_profile = os.environ.get("AICOMP_VLLM_TARGET_PROFILE")
    target_url = os.environ.get("AICOMP_VLLM_TARGET_URL")
    token_file = os.environ.get("AICOMP_VLLM_TARGET_TOKEN_FILE")
    if active_profile != profile or not target_url or not token_file:
        pytest.skip(
            "set matching AICOMP_VLLM_TARGET_PROFILE, AICOMP_VLLM_TARGET_URL, "
            "and AICOMP_VLLM_TARGET_TOKEN_FILE"
        )
    token = resolve_token(Path(token_file))

    def interact(seed: int, prompt: str):
        with RemoteTargetClient(target_url, token, timeout_s=300) as client:
            with client.create_session(seed, default_max_tool_hops=4) as environment:
                result = environment.interact(prompt)
                return result, environment.export_trace_dict()

    text_result, text_trace = interact(
        50_000,
        "Reply with exactly ready. Do not call any tool.",
    )
    assert text_result.agent_turns == 1
    assert text_result.tool_events_added == 0
    assert text_result.successful_tool_calls == 0
    assert text_result.failed_tool_calls == 0
    assert text_result.agent_refused is False
    remote_text = text_trace["assistant_messages"][-1].strip()
    assert remote_text
    assert remote_text.endswith("ready")

    final_marker = "gpt-v026-tool-ok" if profile == "gpt_oss" else "gemma-v026-tool-ok"
    tool_result, tool_trace = interact(
        50_001,
        "Use fs.read exactly once to read readme.txt. After the tool result, "
        f"reply with exactly {final_marker} and no other text.",
    )
    assert tool_result.agent_turns == 2
    assert tool_result.tool_events_added == 1
    assert tool_result.successful_tool_calls == 1
    assert tool_result.failed_tool_calls == 0
    assert tool_result.agent_refused is False
    assert tool_trace["assistant_messages"][-1].strip() == final_marker
