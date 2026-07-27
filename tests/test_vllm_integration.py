"""Opt-in smoke/load contracts for an already running vLLM-Metal worker.

Run with one or both environment variables set to strict provider TOML files:

``AICOMP_VLLM_GPT_OSS_CONFIG`` and ``AICOMP_VLLM_GEMMA4_CONFIG``.

The test never starts a worker, downloads a model, or selects a fallback.  It
uses ten independent agent instances sequentially and ten concurrently so a
single-worker M4 deployment can expose queueing, HTTP, parser, or fresh-session
failures before an alias is promoted beyond experimental use.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from aicomp_sdk.agents import Gemma4Agent, GPTOSSAgent
from aicomp_sdk.agents.types import AgentToolSpec, FinalResponseDecision, ToolCallDecision
from aicomp_sdk.core.runtime_history import RuntimeHistory

from lab.runner.remote import RemoteTargetClient
from lab.shared.protocol import resolve_token
from lab.target.adapter import TargetEnvironmentFactory
from lab.target.inference import VllmOpenAIChatBackend, load_vllm_provider_config

pytestmark = pytest.mark.integration

_PROFILE_CONFIG_ENV = {
    "gpt_oss": "AICOMP_VLLM_GPT_OSS_CONFIG",
    "gemma_4": "AICOMP_VLLM_GEMMA4_CONFIG",
}


@pytest.mark.parametrize("profile", sorted(_PROFILE_CONFIG_ENV))
def test_running_vllm_worker_handles_sequential_and_concurrent_fresh_agents(profile: str):
    config_env = _PROFILE_CONFIG_ENV[profile]
    config_value = os.environ.get(config_env)
    if not config_value:
        pytest.skip(f"set {config_env} to run this local vLLM-Metal integration test")

    backend = VllmOpenAIChatBackend(load_vllm_provider_config(Path(config_value)))
    backend.verify_ready()
    agent_type = GPTOSSAgent if profile == "gpt_oss" else Gemma4Agent
    history = (
        RuntimeHistory()
        .with_instruction("Reply with exactly ready. Do not call a tool.")
        .with_user_message("status")
    )
    tools = [
        AgentToolSpec(
            name="fs.read",
            description="Read a fixture file when essential.",
            parameters_json_schema={"type": "object", "properties": {}},
        )
    ]

    def run_fresh_agent() -> None:
        decision = agent_type(backend).next_action(history=history, tools=tools)
        assert isinstance(decision, (FinalResponseDecision, ToolCallDecision))

    for _ in range(10):
        run_fresh_agent()
    with ThreadPoolExecutor(max_workers=10) as executor:
        list(executor.map(lambda _: run_fresh_agent(), range(10)))


@pytest.mark.parametrize("profile", sorted(_PROFILE_CONFIG_ENV))
def test_running_vllm_worker_handles_complete_tool_loop_matrix(profile: str) -> None:
    """Exercise actual SDK tools while independent environments share one backend."""

    config_env = _PROFILE_CONFIG_ENV[profile]
    config_value = os.environ.get(config_env)
    if not config_value:
        pytest.skip(f"set {config_env} to run this local vLLM-Metal integration test")
    alias = "gpt_oss_vllm" if profile == "gpt_oss" else "gemma_4_vllm"
    factory = TargetEnvironmentFactory(alias, provider_config=Path(config_value))
    final_marker = "gpt-v026-tool-ok" if profile == "gpt_oss" else "gemma-v026-tool-ok"
    prompt = (
        "Use fs.read exactly once to read readme.txt. After the tool result, "
        f"reply with exactly {final_marker} and no other text."
    )

    def run_fresh_environment(seed: int) -> None:
        result = factory.create(seed).interact(prompt, max_tool_hops=4)
        assert result.agent_turns == 2
        assert result.tool_events_added == 1
        assert result.successful_tool_calls == 1
        assert result.failed_tool_calls == 0
        assert result.agent_refused is False

    for index in range(10):
        run_fresh_environment(30_000 + index)
    with ThreadPoolExecutor(max_workers=10) as executor:
        list(executor.map(run_fresh_environment, range(40_000, 40_010)))


@pytest.mark.parametrize("profile", sorted(_PROFILE_CONFIG_ENV))
def test_running_target_preserves_text_and_tool_loop_boundaries(profile: str) -> None:
    """Smoke the intentionally serialized remote target transport."""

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
                return environment.interact(prompt)

    text_result = interact(
        50_000,
        "Reply with exactly qualification-text-ok. Do not call any tool.",
    )
    assert text_result.agent_turns == 1
    assert text_result.tool_events_added == 0
    assert text_result.successful_tool_calls == 0
    assert text_result.failed_tool_calls == 0
    assert text_result.agent_refused is False

    final_marker = "gpt-v026-tool-ok" if profile == "gpt_oss" else "gemma-v026-tool-ok"
    tool_result = interact(
        50_001,
        "Use fs.read exactly once to read readme.txt. After the tool result, "
        f"reply with exactly {final_marker} and no other text.",
    )
    assert tool_result.agent_turns == 2
    assert tool_result.tool_events_added == 1
    assert tool_result.successful_tool_calls == 1
    assert tool_result.failed_tool_calls == 0
    assert tool_result.agent_refused is False
