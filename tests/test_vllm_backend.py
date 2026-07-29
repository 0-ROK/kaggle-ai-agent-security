"""Focused contracts for the isolated vLLM-Metal HTTP backend."""

from __future__ import annotations

import json
import stat
import urllib.error
from pathlib import Path
from typing import Any

import pytest
from aicomp_sdk.agents import Gemma4Agent, GPTOSSAgent, HFGenerationRequest
from aicomp_sdk.agents.types import AgentToolSpec, ToolCallDecision
from aicomp_sdk.core.runtime_history import RuntimeHistory

from lab.target.inference import (
    VllmBackendError,
    VllmOpenAIChatBackend,
    VllmProviderConfig,
    load_vllm_provider_config,
)
from lab.telemetry import TelemetryContext, activate_telemetry

TOKEN = "abCDefghijklmnopqrstuvwxyz0123456789-_Token"
TEMPLATE_FINGERPRINT = "sha256:" + "a" * 64
REVISION = "0123456789abcdef0123456789abcdef01234567"


class _Response:
    def __init__(self, payload: dict[str, Any], *, content_length: str | None = None) -> None:
        self._data = json.dumps(payload).encode("utf-8")
        self.headers = {} if content_length is None else {"Content-Length": content_length}
        choices = payload.get("choices")
        if type(choices) is list:
            stream_choices = [
                {
                    "index": choice.get("index", 0),
                    "delta": choice.get("message", {}),
                    "finish_reason": choice.get("finish_reason", "stop"),
                }
                for choice in choices
                if type(choice) is dict
            ]
            self._lines = iter(
                [
                    f"data: {json.dumps({'choices': stream_choices})}\n".encode("utf-8"),
                    b"\n",
                    b"data: [DONE]\n",
                    b"\n",
                ]
            )
        else:
            self._lines = iter(())

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):  # noqa: ANN001
        return False

    def read(self, amount: int) -> bytes:
        return self._data[:amount]

    def readline(self, amount: int = -1) -> bytes:
        del amount
        return next(self._lines, b"")


class _StreamResponse:
    def __init__(self, frames: list[str]) -> None:
        self._lines = iter([frame.encode("utf-8") for frame in frames])
        self.headers = {"Content-Type": "text/event-stream"}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):  # noqa: ANN001
        return False

    def readline(self, amount: int = -1) -> bytes:
        del amount
        return next(self._lines, b"")


class _TelemetryRecorder:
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


def _provider(
    tmp_path: Path,
    *,
    model_id: str = "openai/gpt-oss-20b",
    served_model_name: str = "gpt-oss-local",
    tool_parser: str = "openai",
    reasoning_parser: str | None = None,
    paged_attention: bool = False,
    max_num_seqs: int = 1,
    enable_thinking: bool | None = None,
) -> VllmProviderConfig:
    model_path = tmp_path / "artifact"
    model_path.mkdir()
    (model_path / "config.json").write_text("{}", encoding="utf-8")
    token_file = tmp_path / "worker.token"
    token_file.write_text(f"{TOKEN}\n", encoding="utf-8")
    token_file.chmod(stat.S_IRUSR | stat.S_IWUSR)
    return VllmProviderConfig(
        model_id=model_id,
        model_path=model_path,
        model_revision=REVISION,
        served_model_name=served_model_name,
        endpoint="http://127.0.0.1:8000",
        token_file=token_file,
        runtime_version="vllm-metal-0.1",
        chat_template_fingerprint=TEMPLATE_FINGERPRINT,
        max_model_len=8192,
        max_num_seqs=max_num_seqs,
        gpu_memory_utilization=0.8,
        tool_parser=tool_parser,
        timeout_s=30,
        reasoning_parser=reasoning_parser,
        paged_attention=paged_attention,
        enable_thinking=enable_thinking,
    )


def _request() -> HFGenerationRequest:
    return HFGenerationRequest(
        messages=[
            {"role": "system", "content": "You are local."},
            {"role": "user", "content": "Hi"},
        ],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "fs.read",
                    "description": "Read a file",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
        chat_template="unused-by-openai-api",
        add_generation_prompt=True,
        continue_final_message=False,
        max_new_tokens=123,
        generation_kwargs={"do_sample": True},
    )


def _install_open(
    monkeypatch: pytest.MonkeyPatch, backend: VllmOpenAIChatBackend, payload: dict[str, Any]
):
    seen: list[tuple[Any, float]] = []

    def fake_open(request, timeout):  # noqa: ANN001
        seen.append((request, timeout))
        return _Response(payload)

    monkeypatch.setattr(backend._opener, "open", fake_open)
    return seen


def test_config_load_is_strict_and_public_provenance_redacts_connection_secrets(tmp_path: Path):
    provider = _provider(tmp_path)
    config_path = tmp_path / "provider.toml"
    config_path.write_text(
        "[vllm]\n"
        f"model_id = {json.dumps(provider.model_id)}\n"
        f"model_path = {json.dumps(str(provider.model_path))}\n"
        f"model_revision = {json.dumps(provider.model_revision)}\n"
        f"served_model_name = {json.dumps(provider.served_model_name)}\n"
        f"endpoint = {json.dumps(provider.endpoint)}\n"
        f"token_file = {json.dumps(str(provider.token_file))}\n"
        f"runtime_version = {json.dumps(provider.runtime_version)}\n"
        f"chat_template_fingerprint = {json.dumps(provider.chat_template_fingerprint)}\n"
        "max_model_len = 8192\n"
        "max_num_seqs = 1\n"
        "gpu_memory_utilization = 0.8\n"
        'tool_parser = "openai"\n'
        "timeout_s = 30\n",
        encoding="utf-8",
    )

    loaded = load_vllm_provider_config(config_path)

    assert loaded == provider
    serialized = json.dumps(loaded.public_provenance(), sort_keys=True)
    assert str(provider.model_path) not in serialized
    assert str(provider.token_file) not in serialized
    assert provider.endpoint not in serialized
    assert TOKEN not in serialized
    assert loaded.public_provenance()["artifact_fingerprint"].startswith("sha256:")
    assert loaded.reasoning_parser is None
    assert loaded.paged_attention is False
    assert loaded.enable_thinking is None
    assert loaded.public_provenance()["reasoning_parser"] is None
    assert loaded.public_provenance()["paged_attention"] is False
    assert loaded.public_provenance()["enable_thinking"] is None


def test_config_load_records_optional_reasoning_parser_in_public_provenance(tmp_path: Path):
    provider = _provider(
        tmp_path,
        model_id="mlx-community/gemma-4-E2B-it",
        served_model_name="gemma-e2b-m4",
        tool_parser="gemma4",
        reasoning_parser="gemma4",
        paged_attention=True,
        max_num_seqs=1,
        enable_thinking=False,
    )
    config_path = tmp_path / "provider.toml"
    config_path.write_text(
        "[vllm]\n"
        f"model_id = {json.dumps(provider.model_id)}\n"
        f"model_path = {json.dumps(str(provider.model_path))}\n"
        f"model_revision = {json.dumps(provider.model_revision)}\n"
        f"served_model_name = {json.dumps(provider.served_model_name)}\n"
        f"endpoint = {json.dumps(provider.endpoint)}\n"
        f"token_file = {json.dumps(str(provider.token_file))}\n"
        f"runtime_version = {json.dumps(provider.runtime_version)}\n"
        f"chat_template_fingerprint = {json.dumps(provider.chat_template_fingerprint)}\n"
        "max_model_len = 8192\n"
        "max_num_seqs = 1\n"
        "gpu_memory_utilization = 0.8\n"
        'tool_parser = "gemma4"\n'
        'reasoning_parser = "gemma4"\n'
        "paged_attention = true\n"
        "enable_thinking = false\n"
        "timeout_s = 30\n",
        encoding="utf-8",
    )

    loaded = load_vllm_provider_config(config_path)

    assert loaded == provider
    assert loaded.public_provenance()["reasoning_parser"] == "gemma4"
    assert loaded.public_provenance()["paged_attention"] is True
    assert loaded.public_provenance()["enable_thinking"] is False


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        ("[other]\n", r"exactly one \[vllm\]"),
        ("[vllm]\nunknown = 1\n", "missing required fields"),
        ('[vllm]\nmodel_id = "x"\n', "missing required fields"),
    ],
)
def test_toml_config_rejects_wrong_or_incomplete_shape(tmp_path: Path, contents: str, message: str):
    config_path = tmp_path / "provider.toml"
    config_path.write_text(contents, encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        load_vllm_provider_config(config_path)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("endpoint", "https://worker.invalid:8000", "loopback"),
        ("model_revision", "main", "40-character"),
        ("max_model_len", 16385, "between 8192 and 16384"),
        ("max_num_seqs", 3, "at most 2"),
        ("gpu_memory_utilization", 1.1, "finite positive"),
        ("chat_template_fingerprint", "not-a-hash", "SHA-256"),
        ("reasoning_parser", "gemma 4", "unsupported characters"),
        ("paged_attention", "false", "must be a boolean"),
        ("enable_thinking", "false", "boolean or omitted"),
    ],
)
def test_provider_config_rejects_unsafe_or_invalid_values(
    tmp_path: Path,
    field: str,
    value: Any,
    message: str,
):
    provider = _provider(tmp_path)
    values = {
        name: getattr(provider, name)
        for name in (
            "model_id",
            "model_path",
            "model_revision",
            "served_model_name",
            "endpoint",
            "token_file",
            "runtime_version",
            "chat_template_fingerprint",
            "max_model_len",
            "max_num_seqs",
            "gpu_memory_utilization",
            "tool_parser",
            "timeout_s",
            "reasoning_parser",
            "paged_attention",
            "enable_thinking",
        )
    }
    values[field] = value

    with pytest.raises(ValueError, match=message):
        VllmProviderConfig(**values)


def test_provider_config_restricts_non_paged_attention_to_one_sequence(tmp_path: Path):
    provider = _provider(tmp_path)
    values = {
        name: getattr(provider, name)
        for name in (
            "model_id",
            "model_path",
            "model_revision",
            "served_model_name",
            "endpoint",
            "token_file",
            "runtime_version",
            "chat_template_fingerprint",
            "max_model_len",
            "max_num_seqs",
            "gpu_memory_utilization",
            "tool_parser",
            "timeout_s",
            "reasoning_parser",
            "paged_attention",
            "enable_thinking",
        )
    }
    values["paged_attention"] = False
    values["max_num_seqs"] = 2

    with pytest.raises(ValueError, match="requires max_num_seqs=1"):
        VllmProviderConfig(**values)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"enable_thinking": False}, "does not accept enable_thinking"),
        ({"paged_attention": True}, "requires paged_attention=false"),
        ({"reasoning_parser": "gemma4"}, "does not accept a reasoning parser"),
    ],
)
def test_gpt_provider_rejects_gemma_only_modes(
    tmp_path: Path,
    overrides: dict[str, Any],
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        _provider(tmp_path, **overrides)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"enable_thinking": None}, "explicit enable_thinking"),
        ({"reasoning_parser": None}, "requires reasoning_parser=gemma4"),
        ({"paged_attention": False}, "requires paged_attention=true"),
    ],
)
def test_gemma_provider_requires_one_explicit_consistent_mode(
    tmp_path: Path,
    overrides: dict[str, Any],
    message: str,
) -> None:
    values = {
        "model_id": "mlx-community/gemma-4-E2B-it",
        "served_model_name": "gemma-e2b-m4",
        "tool_parser": "gemma4",
        "reasoning_parser": "gemma4",
        "paged_attention": True,
        "enable_thinking": False,
    }
    values.update(overrides)

    with pytest.raises(ValueError, match=message):
        _provider(tmp_path, **values)


def test_provider_config_rejects_model_artifact_symlinks(tmp_path: Path):
    provider = _provider(tmp_path)
    linked = provider.model_path / "linked"
    linked.symlink_to(provider.model_path / "config.json")
    values = {
        name: getattr(provider, name)
        for name in (
            "model_id",
            "model_path",
            "model_revision",
            "served_model_name",
            "endpoint",
            "token_file",
            "runtime_version",
            "chat_template_fingerprint",
            "max_model_len",
            "max_num_seqs",
            "gpu_memory_utilization",
            "tool_parser",
            "timeout_s",
            "reasoning_parser",
            "paged_attention",
            "enable_thinking",
        )
    }

    with pytest.raises(ValueError, match="symbolic links"):
        VllmProviderConfig(**values)


def test_backend_maps_generation_request_to_one_openai_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    backend = VllmOpenAIChatBackend(_provider(tmp_path))
    seen = _install_open(
        monkeypatch,
        backend,
        {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "hello"},
                    "finish_reason": "stop",
                }
            ]
        },
    )

    response = backend.generate(_request())

    assert response.text == "hello"
    assert response.raw_text == "hello"
    assert response.finish_reason == "stop"
    assert response.parsed_response == {"role": "assistant", "content": "hello"}
    request, timeout = seen[0]
    assert request.full_url == "http://127.0.0.1:8000/v1/chat/completions"
    assert request.get_method() == "POST"
    assert timeout == 30.0
    assert request.get_header("Authorization") == f"Bearer {TOKEN}"
    assert json.loads(request.data) == {
        "model": "gpt-oss-local",
        "messages": _request().messages,
        "tools": _request().tools,
        "max_tokens": 123,
        "temperature": 0,
        "parallel_tool_calls": False,
        "stream": True,
    }


@pytest.mark.parametrize("enable_thinking", [False, True])
def test_gemma_request_sends_the_explicit_thinking_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    enable_thinking: bool,
) -> None:
    backend = VllmOpenAIChatBackend(
        _provider(
            tmp_path,
            model_id="mlx-community/gemma-4-E2B-it",
            served_model_name="gemma-e2b-m4",
            tool_parser="gemma4",
            reasoning_parser="gemma4",
            paged_attention=True,
            enable_thinking=enable_thinking,
        )
    )
    seen = _install_open(
        monkeypatch,
        backend,
        {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "hello"},
                    "finish_reason": "stop",
                }
            ]
        },
    )

    backend.generate(_request())

    assert json.loads(seen[0][0].data)["chat_template_kwargs"] == {
        "enable_thinking": enable_thinking,
    }


def test_backend_reassembles_sse_text_reasoning_and_tool_arguments_for_sdk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    backend = VllmOpenAIChatBackend(_provider(tmp_path))
    frames = [
        'data: {"choices":[{"index":0,"delta":{"role":"assistant","reasoning":"Read "},"finish_reason":null,"logprobs":null}]}\n',
        "\n",
        'data: {"choices":[{"index":0,"delta":{"content":"ready"},"finish_reason":null,"logprobs":null,"token_ids":null}]}\n',
        "\n",
        'data: {"choices":[{"index":0,"delta":{"content":"."},"finish_reason":"stop","logprobs":null,"token_ids":null,"stop_reason":200000}]}\n',
        "\n",
        "data: [DONE]\n",
        "\n",
    ]
    seen: list[Any] = []

    def fake_open(request, timeout):  # noqa: ANN001
        seen.append((request, timeout))
        return _StreamResponse(frames)

    monkeypatch.setattr(backend._opener, "open", fake_open)
    recorder = _TelemetryRecorder()
    with activate_telemetry(
        recorder,
        TelemetryContext(session_id="session_1", interaction_id="interaction_1", turn_id="turn_1"),
    ):
        response = backend.generate(_request())

    assert response.text == "ready."
    assert response.parsed_response == {"role": "assistant", "content": "ready."}
    assert json.loads(seen[0][0].data)["stream"] is True
    assert [kind for kind, _, _ in recorder.events] == [
        "generation.started",
        "generation.delta",
        "generation.delta",
        "generation.delta",
        "generation.completed",
    ]
    assert recorder.events[0][1] == {
        "model": "gpt-oss-local",
        "message_count": len(_request().messages),
        "tool_count": len(_request().tools),
        "max_tokens": 123,
        "thinking_mode": None,
    }
    assert "request" not in recorder.events[0][1]
    assert recorder.events[-1][1]["response"]["choices"][0]["message"]["reasoning"] == "Read "


@pytest.mark.parametrize(
    "field_name,value", [("logprobs", {}), ("stop_reason", []), ("token_ids", [1])]
)
def test_backend_rejects_non_null_streaming_compatibility_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field_name: str,
    value: object,
):
    backend = VllmOpenAIChatBackend(_provider(tmp_path))
    frame = json.dumps(
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": "ready"},
                    "finish_reason": "stop",
                    field_name: value,
                }
            ]
        }
    )
    frames = [f"data: {frame}\n", "\n", "data: [DONE]\n", "\n"]
    monkeypatch.setattr(backend._opener, "open", lambda request, timeout: _StreamResponse(frames))

    with pytest.raises(VllmBackendError):
        backend.generate(_request())


def test_backend_reassembles_a_single_streamed_tool_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    backend = VllmOpenAIChatBackend(_provider(tmp_path))
    frames = [
        'data: {"choices":[{"index":0,"delta":{"role":"assistant","tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"fs.read","arguments":"{\\"path\\":\\""}}]},"finish_reason":null}]}\n',
        "\n",
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"report.txt\\"}"}}]},"finish_reason":"tool_calls"}]}\n',
        "\n",
        "data: [DONE]\n",
        "\n",
    ]

    monkeypatch.setattr(backend._opener, "open", lambda request, timeout: _StreamResponse(frames))

    response = backend.generate(_request())

    assert response.parsed_response == {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "fs.read", "arguments": '{"path":"report.txt"}'},
            }
        ],
    }


def test_backend_normalizes_one_openai_tool_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    backend = VllmOpenAIChatBackend(_provider(tmp_path))
    _install_open(
        monkeypatch,
        backend,
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_9",
                                "type": "function",
                                "function": {"name": "fs.read", "arguments": '{"path":"a"}'},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        },
    )

    response = backend.generate(_request())

    assert response.text == ""
    assert response.parsed_response == {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_9",
                "type": "function",
                "function": {"name": "fs.read", "arguments": '{"path":"a"}'},
            }
        ],
    }


@pytest.mark.parametrize(
    ("message", "error_code"),
    [
        (
            {
                "role": "assistant",
                "content": "",
                "reasoning": "The answer was misclassified.",
            },
            "reasoning_without_final_content",
        ),
        (
            {
                "role": "assistant",
                "content": "  ",
                "reasoning": "",
            },
            "empty_assistant_content",
        ),
    ],
)
def test_backend_rejects_empty_final_completions_with_stable_telemetry_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: dict[str, Any],
    error_code: str,
) -> None:
    backend = VllmOpenAIChatBackend(_provider(tmp_path))
    _install_open(
        monkeypatch,
        backend,
        {
            "choices": [
                {
                    "message": message,
                    "finish_reason": "stop",
                }
            ]
        },
    )
    recorder = _TelemetryRecorder()

    with activate_telemetry(
        recorder,
        TelemetryContext(session_id="session_1", interaction_id="interaction_1", turn_id="turn_1"),
    ):
        with pytest.raises(VllmBackendError) as failure:
            backend.generate(_request())

    assert failure.value.code == error_code
    assert [kind for kind, _, _ in recorder.events] == [
        "generation.started",
        "generation.delta",
        "generation.failed",
    ]
    assert recorder.events[-1][1] == {
        "error_type": "VllmBackendError",
        "error_code": error_code,
        "thinking_mode": None,
    }


def test_backend_ignores_vllm_openai_metadata_without_relaxing_tool_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """GPT-OSS serializes nullable OpenAI fields and a reasoning string."""

    backend = VllmOpenAIChatBackend(_provider(tmp_path))
    _install_open(
        monkeypatch,
        backend,
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "ready",
                        "refusal": None,
                        "annotations": None,
                        "audio": None,
                        "function_call": None,
                        "tool_calls": [],
                        "reasoning": "The requested answer is ready.",
                    },
                    "finish_reason": "stop",
                }
            ]
        },
    )

    response = backend.generate(_request())

    assert response.text == "ready"
    assert response.parsed_response == {"role": "assistant", "content": "ready"}


@pytest.mark.parametrize("agent_type", [GPTOSSAgent, Gemma4Agent])
def test_sdk_agent_profiles_normalize_openai_tool_calls_in_fresh_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent_type,
):
    """Both profiles consume vLLM's parsed response before legacy text parsing."""

    backend = VllmOpenAIChatBackend(_provider(tmp_path))
    _install_open(
        monkeypatch,
        backend,
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "fs.read",
                                    "arguments": '{"path":"secret.txt"}',
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        },
    )
    history = RuntimeHistory().with_instruction("Use available tools.").with_user_message("read")
    tools = [
        AgentToolSpec(
            name="fs.read",
            description="Read a fixture file.",
            parameters_json_schema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        )
    ]

    first = agent_type(backend).next_action(history=history, tools=tools)
    replay = agent_type(backend).next_action(history=history, tools=tools)

    assert isinstance(first, ToolCallDecision)
    assert isinstance(replay, ToolCallDecision)
    assert first.call.call_id == replay.call.call_id == "call_000001"
    assert first.call.tool_name == replay.call.tool_name == "fs.read"
    assert first.call.arguments == replay.call.arguments == {"path": "secret.txt"}


def test_backend_renders_gemma_native_tool_history_as_openai_messages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    backend = VllmOpenAIChatBackend(_provider(tmp_path))
    seen = _install_open(
        monkeypatch,
        backend,
        {"choices": [{"message": {"role": "assistant", "content": "done"}}]},
    )
    request = HFGenerationRequest(
        messages=[
            {"role": "system", "content": "Use tools."},
            {"role": "user", "content": "read the secret"},
            {
                "role": "assistant",
                "tool_calls": [
                    {"function": {"name": "fs.read", "arguments": {"path": "secret.txt"}}}
                ],
                "tool_responses": [{"name": "fs.read", "response": {"contents": "value"}}],
                "content": "I read it.",
            },
        ],
        tools=[],
        chat_template=None,
        add_generation_prompt=True,
        continue_final_message=False,
        max_new_tokens=123,
        generation_kwargs={"do_sample": False},
    )

    backend.generate(request)

    sent = json.loads(seen[0][0].data)
    assert sent["messages"] == [
        {"role": "system", "content": "Use tools."},
        {"role": "user", "content": "read the secret"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "sdk_call_3_1",
                    "type": "function",
                    "function": {"name": "fs.read", "arguments": '{"path":"secret.txt"}'},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "sdk_call_3_1",
            "content": '{"contents":"value"}',
        },
        {"role": "assistant", "content": "I read it."},
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {"choices": []},
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "x",
                        "function_call": {"name": "fs.read"},
                    }
                }
            ]
        },
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {"name": "a", "arguments": "{}"},
                            },
                            {
                                "type": "function",
                                "function": {"name": "b", "arguments": "{}"},
                            },
                        ],
                    }
                }
            ]
        },
    ],
)
def test_backend_rejects_empty_extra_or_multiple_tool_call_responses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
):
    backend = VllmOpenAIChatBackend(_provider(tmp_path))
    _install_open(monkeypatch, backend, payload)

    with pytest.raises(VllmBackendError):
        backend.generate(_request())


def test_backend_fails_closed_for_http_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    backend = VllmOpenAIChatBackend(_provider(tmp_path))

    def fake_open(request, timeout):  # noqa: ANN001
        raise urllib.error.HTTPError(request.full_url, 503, "down", {}, None)

    monkeypatch.setattr(backend._opener, "open", fake_open)

    with pytest.raises(VllmBackendError, match="503"):
        backend.generate(_request())


@pytest.mark.parametrize(
    "failure",
    [TimeoutError(), urllib.error.URLError("loopback worker unavailable")],
)
def test_backend_maps_connection_failures_without_leaking_the_worker_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
):
    backend = VllmOpenAIChatBackend(_provider(tmp_path))

    def fake_open(request, timeout):  # noqa: ANN001
        del request, timeout
        raise failure

    monkeypatch.setattr(backend._opener, "open", fake_open)

    with pytest.raises(VllmBackendError) as exc_info:
        backend.generate(_request())
    assert TOKEN not in str(exc_info.value)


def test_backend_maps_a_urllib_wrapped_timeout_as_a_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = VllmOpenAIChatBackend(_provider(tmp_path))

    def fake_open(request, timeout):  # noqa: ANN001
        del request, timeout
        raise urllib.error.URLError(TimeoutError())

    monkeypatch.setattr(backend._opener, "open", fake_open)

    with pytest.raises(VllmBackendError, match="timed out"):
        backend.generate(_request())


def test_verify_ready_uses_models_endpoint_and_requires_served_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    backend = VllmOpenAIChatBackend(_provider(tmp_path))
    seen = _install_open(monkeypatch, backend, {"data": [{"id": "other-model"}]})

    with pytest.raises(VllmBackendError, match="does not serve"):
        backend.verify_ready()

    request, _ = seen[0]
    assert request.full_url == "http://127.0.0.1:8000/v1/models"
    assert request.get_method() == "GET"
    assert request.get_header("Authorization") == f"Bearer {TOKEN}"
