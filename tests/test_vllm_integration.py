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
