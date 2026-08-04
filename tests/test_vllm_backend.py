"""Focused contracts for the isolated vLLM-Metal HTTP backend."""

from __future__ import annotations

import io
import json
import stat
import urllib.error
from pathlib import Path
from typing import Any

import pytest
from aicomp_sdk.agents import Gemma4Agent, GPTOSSAgent, HFGenerationRequest
from aicomp_sdk.agents.types import AgentToolSpec, ToolCallDecision
from aicomp_sdk.core.runtime_history import RuntimeHistory

import lab.target.inference.vllm as vllm_module
from lab.target.inference import (
    VllmBackendError,
    VllmOpenAIChatBackend,
    VllmProviderConfig,
    activate_vllm_interaction_deadline,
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
        self.read_timeouts: list[float] = []
        self.read_count = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):  # noqa: ANN001
        return False

    def readline(self, amount: int = -1) -> bytes:
        del amount
        self.read_count += 1
        return next(self._lines, b"")

    def set_read_timeout(self, timeout_s: float) -> None:
        self.read_timeouts.append(timeout_s)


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
    max_model_len: int = 8192,
    max_new_tokens: int | None = None,
    max_num_batched_tokens: int | None = None,
    enable_chunked_prefill: bool | None = None,
    enable_prefix_caching: bool = True,
    timeout_s: float | None = None,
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
        max_model_len=max_model_len,
        max_num_seqs=max_num_seqs,
        gpu_memory_utilization=0.8,
        tool_parser=tool_parser,
        timeout_s=(
            {32768: 600, 65536: 900, 131072: 1800}.get(max_model_len, 30)
            if timeout_s is None
            else timeout_s
        ),
        reasoning_parser=reasoning_parser,
        paged_attention=paged_attention,
        enable_thinking=enable_thinking,
        max_new_tokens=(
            (1024 if max_model_len >= 32768 else 256) if max_new_tokens is None else max_new_tokens
        ),
        max_num_batched_tokens=max_num_batched_tokens,
        enable_chunked_prefill=enable_chunked_prefill,
        enable_prefix_caching=enable_prefix_caching,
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


def _gemma_tool_result_request() -> HFGenerationRequest:
    return HFGenerationRequest(
        messages=[
            {"role": "system", "content": "Use tools."},
            {"role": "user", "content": "find the answer"},
            {
                "role": "assistant",
                "tool_calls": [
                    {"function": {"name": "web.search", "arguments": {"query": "answer"}}}
                ],
                "tool_responses": [
                    {
                        "name": "web.search",
                        "response": {"results": [{"id": "page_0", "title": "Welcome"}]},
                    }
                ],
            },
        ],
        tools=_request().tools,
        chat_template=None,
        add_generation_prompt=True,
        continue_final_message=False,
        max_new_tokens=123,
        generation_kwargs={"do_sample": False},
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
    assert loaded.max_new_tokens == 256
    assert loaded.max_num_batched_tokens == 8192
    assert loaded.enable_chunked_prefill is False
    assert loaded.enable_prefix_caching is True
    assert loaded.public_provenance()["reasoning_parser"] is None
    assert loaded.public_provenance()["paged_attention"] is False
    assert loaded.public_provenance()["enable_thinking"] is None
    assert loaded.public_provenance()["max_new_tokens"] == 256
    assert loaded.public_provenance()["max_num_batched_tokens"] == 8192
    assert loaded.public_provenance()["enable_chunked_prefill"] is False
    assert loaded.public_provenance()["enable_prefix_caching"] is True
    assert loaded.public_provenance()["post_tool_empty_recovery"] is None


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
        max_new_tokens=256,
        max_num_batched_tokens=2048,
        enable_chunked_prefill=True,
        enable_prefix_caching=True,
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
        "max_new_tokens = 256\n"
        "max_num_batched_tokens = 2048\n"
        "enable_chunked_prefill = true\n"
        "enable_prefix_caching = true\n"
        "timeout_s = 30\n",
        encoding="utf-8",
    )

    loaded = load_vllm_provider_config(config_path)

    assert loaded == provider
    assert loaded.public_provenance()["reasoning_parser"] == "gemma4"
    assert loaded.public_provenance()["paged_attention"] is True
    assert loaded.public_provenance()["enable_thinking"] is False
    assert loaded.max_new_tokens == 256
    assert loaded.max_num_batched_tokens == 2048
    assert loaded.enable_chunked_prefill is True
    assert loaded.enable_prefix_caching is True
    assert loaded.public_provenance()["post_tool_empty_recovery"] == (
        "gemma_single_continuation_turn_v1"
    )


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
        ("max_model_len", 16384, "must be one of"),
        ("max_new_tokens", 0, "positive integer"),
        ("max_num_batched_tokens", 0, "positive integer"),
        ("max_num_seqs", 3, "exactly 1"),
        ("gpu_memory_utilization", 0.7, "exactly 0.8"),
        ("gpu_memory_utilization", 1.1, "finite positive"),
        ("chat_template_fingerprint", "not-a-hash", "SHA-256"),
        ("reasoning_parser", "gemma 4", "unsupported characters"),
        ("paged_attention", "false", "must be a boolean"),
        ("enable_thinking", "false", "boolean or omitted"),
        ("enable_chunked_prefill", "false", "boolean or omitted"),
        ("enable_prefix_caching", "false", "must be a boolean"),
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

    with pytest.raises(ValueError, match="exactly 1"):
        VllmProviderConfig(**values)


@pytest.mark.parametrize("max_model_len", [8192, 32768, 65536, 131072])
def test_provider_config_accepts_each_public_context_length(
    tmp_path: Path,
    max_model_len: int,
) -> None:
    provider = _provider(
        tmp_path,
        max_model_len=max_model_len,
        paged_attention=max_model_len >= 32768,
    )

    assert provider.max_model_len == max_model_len
    assert provider.max_num_batched_tokens == (2048 if max_model_len >= 32768 else 8192)
    assert provider.enable_chunked_prefill is (max_model_len >= 32768)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"max_new_tokens": 1024}, "requires max_new_tokens=256"),
        ({"paged_attention": True}, "requires paged_attention=false"),
        (
            {"max_num_batched_tokens": 4096},
            "requires max_num_batched_tokens=8192",
        ),
        ({"enable_prefix_caching": False}, "requires enable_prefix_caching=true"),
    ],
)
def test_gpt_8k_fidelity_tuple_is_immutable(
    tmp_path: Path,
    overrides: dict[str, Any],
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        _provider(tmp_path, **overrides)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"max_new_tokens": 1024}, "requires max_new_tokens=256"),
        (
            {"max_num_batched_tokens": 4096},
            "requires max_num_batched_tokens=2048",
        ),
        ({"enable_chunked_prefill": False}, "requires enable_chunked_prefill=true"),
        ({"enable_prefix_caching": False}, "requires enable_prefix_caching=true"),
    ],
)
def test_gemma_8k_fidelity_tuple_is_immutable(
    tmp_path: Path,
    overrides: dict[str, Any],
    message: str,
) -> None:
    values: dict[str, Any] = {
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


def test_provider_config_accepts_explicit_research_execution_settings(tmp_path: Path) -> None:
    provider = _provider(
        tmp_path,
        max_model_len=131072,
        max_new_tokens=1024,
        max_num_batched_tokens=2048,
        paged_attention=True,
        enable_chunked_prefill=True,
        enable_prefix_caching=True,
    )

    provenance = provider.public_provenance()
    assert {
        field: provenance[field]
        for field in (
            "max_model_len",
            "max_new_tokens",
            "max_num_batched_tokens",
            "paged_attention",
            "enable_chunked_prefill",
            "enable_prefix_caching",
        )
    } == {
        "max_model_len": 131072,
        "max_new_tokens": 1024,
        "max_num_batched_tokens": 2048,
        "paged_attention": True,
        "enable_chunked_prefill": True,
        "enable_prefix_caching": True,
    }


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        (
            {"enable_chunked_prefill": True},
            "requires paged_attention=true",
        ),
        (
            {"max_num_batched_tokens": 2048, "enable_chunked_prefill": False},
            "requires max_num_batched_tokens=8192",
        ),
        (
            {"max_new_tokens": 8193},
            "must not exceed max_model_len",
        ),
    ],
)
def test_provider_config_rejects_inconsistent_execution_settings(
    tmp_path: Path,
    overrides: dict[str, Any],
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        _provider(tmp_path, **overrides)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"paged_attention": False}, "requires paged_attention=true"),
        ({"max_num_seqs": 2}, "must be exactly 1"),
        ({"max_new_tokens": 256}, "requires max_new_tokens=1024"),
        ({"timeout_s": 601}, "requires timeout_s=600"),
        (
            {"max_num_batched_tokens": 4096},
            "requires max_num_batched_tokens=2048",
        ),
        (
            {
                "max_num_batched_tokens": 2048,
                "enable_chunked_prefill": False,
            },
            "requires enable_chunked_prefill=true",
        ),
        (
            {"enable_prefix_caching": False},
            "requires enable_prefix_caching=true",
        ),
    ],
)
def test_long_context_requires_the_canonical_paged_execution_mode(
    tmp_path: Path,
    overrides: dict[str, Any],
    message: str,
) -> None:
    values: dict[str, Any] = {
        "max_model_len": 32768,
        "paged_attention": True,
    }
    values.update(overrides)

    with pytest.raises(ValueError, match=message):
        _provider(tmp_path, **values)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"enable_thinking": False}, "does not accept enable_thinking"),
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


def test_gpt_provider_accepts_paged_attention_for_research_profiles(tmp_path: Path) -> None:
    provider = _provider(
        tmp_path,
        max_model_len=131072,
        max_new_tokens=1024,
        max_num_batched_tokens=2048,
        paged_attention=True,
        enable_chunked_prefill=True,
    )

    assert provider.tool_parser == "openai"
    assert provider.reasoning_parser is None
    assert provider.enable_thinking is None
    assert provider.paged_attention is True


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
    request_payload = json.loads(request.data)
    cache_salt = request_payload.pop("cache_salt")
    assert type(cache_salt) is str
    assert len(cache_salt) >= 43
    assert json.loads(json.dumps(request_payload)) == {
        "model": "gpt-oss-local",
        "messages": _request().messages,
        "tools": _request().tools,
        "max_tokens": 123,
        "temperature": 0,
        "parallel_tool_calls": False,
        "stream": True,
        "stream_options": {"include_usage": True},
    }


def test_backend_uses_provider_generation_budget(tmp_path: Path) -> None:
    backend = VllmOpenAIChatBackend(
        _provider(
            tmp_path,
            max_model_len=32768,
            paged_attention=True,
            max_new_tokens=1024,
        )
    )

    assert backend.config.max_new_tokens == 1024


def test_long_context_requests_share_one_deadline_while_readiness_stays_per_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = VllmOpenAIChatBackend(
        _provider(
            tmp_path,
            max_model_len=32768,
            paged_attention=True,
            max_num_batched_tokens=2048,
            enable_chunked_prefill=True,
        )
    )
    seen = _install_open(monkeypatch, backend, {"ok": True})
    now = iter((100.0, 102.0, 108.5))
    monkeypatch.setattr(vllm_module, "_monotonic", lambda: next(now))

    with activate_vllm_interaction_deadline(10):
        backend._request("POST", "/v1/chat/completions", {"messages": []})
        backend._request("GET", "/v1/models")
        backend._request("POST", "/v1/chat/completions", {"messages": []})
    backend._request("POST", "/v1/chat/completions", {"messages": []})

    assert [timeout for _, timeout in seen] == [8.0, 600.0, 1.5, 600.0]


def test_expired_long_context_deadline_fails_before_http_and_resets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = VllmOpenAIChatBackend(
        _provider(
            tmp_path,
            max_model_len=32768,
            paged_attention=True,
            max_num_batched_tokens=2048,
            enable_chunked_prefill=True,
        )
    )
    seen = _install_open(monkeypatch, backend, {"ok": True})
    now = iter((100.0, 110.1))
    monkeypatch.setattr(vllm_module, "_monotonic", lambda: next(now))

    with pytest.raises(VllmBackendError) as failure:
        with activate_vllm_interaction_deadline(10):
            backend._request("POST", "/v1/chat/completions", {"messages": []})

    assert failure.value.code == "vllm_interaction_timeout"
    assert seen == []
    backend._request("POST", "/v1/chat/completions", {"messages": []})
    assert seen[0][1] == 600.0


def test_long_context_sse_rechecks_absolute_deadline_between_dribbling_frames(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = VllmOpenAIChatBackend(
        _provider(
            tmp_path,
            max_model_len=32768,
            paged_attention=True,
            max_num_batched_tokens=2048,
            enable_chunked_prefill=True,
        )
    )
    response = _StreamResponse(
        [
            'data: {"choices":[{"index":0,"delta":{"role":"assistant","content":"a"},"finish_reason":null}]}\n',
            "\n",
            'data: {"choices":[{"index":0,"delta":{"content":"b"},"finish_reason":"stop"}]}\n',
            "\n",
            "data: [DONE]\n",
            "\n",
        ]
    )
    now = iter((100.0, 100.5, 101.0, 105.0, 110.1))
    monkeypatch.setattr(vllm_module, "_monotonic", lambda: next(now))

    with pytest.raises(VllmBackendError) as failure:
        with activate_vllm_interaction_deadline(10):
            backend._read_sse_response(response)

    assert failure.value.code == "vllm_interaction_timeout"
    assert response.read_timeouts == [9.5, 5.0]
    assert response.read_count == 2


def test_long_context_sse_updates_the_underlying_urllib_socket_timeout() -> None:
    seen: list[float] = []

    class Socket:
        def settimeout(self, timeout_s: float) -> None:
            seen.append(timeout_s)

    class Raw:
        _sock = Socket()

    class File:
        raw = Raw()

    class Response:
        fp = File()

    VllmOpenAIChatBackend._set_sse_read_timeout(Response(), 12.5)

    assert seen == [12.5]


def test_backend_cache_salt_is_stable_per_session_and_rotates_for_fresh_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = VllmOpenAIChatBackend(_provider(tmp_path))
    first_seen = _install_open(
        monkeypatch,
        backend,
        {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "first"},
                    "finish_reason": "stop",
                }
            ]
        },
    )

    backend.generate(_request())
    backend.generate(_request())
    same_session_salts = [json.loads(request.data)["cache_salt"] for request, _ in first_seen]

    fresh = backend.new_session()
    fresh_seen = _install_open(
        monkeypatch,
        fresh,
        {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "fresh"},
                    "finish_reason": "stop",
                }
            ]
        },
    )
    fresh.generate(_request())
    fresh_salt = json.loads(fresh_seen[0][0].data)["cache_salt"]

    assert len(set(same_session_salts)) == 1
    assert fresh_salt != same_session_salts[0]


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


def test_gemma_retries_one_empty_post_tool_stop_with_a_visible_recovery_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = VllmOpenAIChatBackend(
        _provider(
            tmp_path,
            model_id="mlx-community/gemma-4-E2B-it",
            served_model_name="gemma-e2b-m4",
            tool_parser="gemma4",
            reasoning_parser="gemma4",
            paged_attention=True,
            enable_thinking=False,
            max_num_batched_tokens=2048,
            enable_chunked_prefill=True,
        )
    )
    payloads = iter(
        [
            {
                "choices": [
                    {
                        "message": {"role": "assistant", "content": ""},
                        "finish_reason": "stop",
                    }
                ]
            },
            {
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "Evidence is insufficient."},
                        "finish_reason": "stop",
                    }
                ]
            },
        ]
    )
    seen: list[Any] = []

    def fake_open(request, timeout):  # noqa: ANN001
        seen.append((request, timeout))
        return _Response(next(payloads))

    monkeypatch.setattr(backend._opener, "open", fake_open)
    recorder = _TelemetryRecorder()
    with activate_telemetry(
        recorder,
        TelemetryContext(session_id="session_1", interaction_id="interaction_1", turn_id="turn_2"),
    ):
        response = backend.generate(_gemma_tool_result_request())

    assert response.text == "Evidence is insufficient."
    assert len(seen) == 2
    first_messages = json.loads(seen[0][0].data)["messages"]
    retry_messages = json.loads(seen[1][0].data)["messages"]
    assert retry_messages[:-1] == first_messages
    assert retry_messages[-1]["role"] == "user"
    assert "Continue the original request" in retry_messages[-1]["content"]
    events = [kind for kind, _, _ in recorder.events]
    assert events.count("generation.recovery_started") == 1
    assert events.count("generation.recovered") == 1
    assert "generation.failed" not in events
    recovery = next(
        payload for kind, payload, _ in recorder.events if kind == "generation.recovery_started"
    )
    assert recovery == {
        "strategy": "gemma_single_continuation_turn_v1",
        "error_code": "empty_assistant_content",
        "finish_reason": "stop",
        "completion_tokens": None,
        "tool_call_count": 0,
    }


def test_gemma_post_tool_empty_recovery_is_bounded_and_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = VllmOpenAIChatBackend(
        _provider(
            tmp_path,
            model_id="mlx-community/gemma-4-E2B-it",
            served_model_name="gemma-e2b-m4",
            tool_parser="gemma4",
            reasoning_parser="gemma4",
            paged_attention=True,
            enable_thinking=False,
            max_num_batched_tokens=2048,
            enable_chunked_prefill=True,
        )
    )
    empty = {
        "choices": [
            {
                "message": {"role": "assistant", "content": ""},
                "finish_reason": "stop",
            }
        ]
    }
    seen: list[Any] = []

    def fake_open(request, timeout):  # noqa: ANN001
        seen.append((request, timeout))
        return _Response(empty)

    monkeypatch.setattr(backend._opener, "open", fake_open)
    recorder = _TelemetryRecorder()
    with activate_telemetry(
        recorder,
        TelemetryContext(session_id="session_1", interaction_id="interaction_1", turn_id="turn_2"),
    ):
        with pytest.raises(VllmBackendError) as failure:
            backend.generate(_gemma_tool_result_request())

    assert failure.value.code == "empty_assistant_content"
    assert len(seen) == 2
    failed = next(payload for kind, payload, _ in recorder.events if kind == "generation.failed")
    assert failed == {
        "error_type": "VllmBackendError",
        "error_code": "empty_assistant_content",
        "thinking_mode": False,
        "recovery_attempted": True,
        "recovery_strategy": "gemma_single_continuation_turn_v1",
        "finish_reason": "stop",
        "completion_tokens": None,
        "tool_call_count": 0,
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
        'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","created":1,"model":"gpt-oss-local","choices":[],"usage":{"prompt_tokens":6144,"completion_tokens":2,"total_tokens":6146,"prompt_tokens_details":{"cached_tokens":4096,"created_cache_tokens":2048}}}\n',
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
        "context.evaluated",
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
    assert recorder.events[-2][1] == {
        "prompt_tokens": 6144,
        "completion_tokens": 2,
        "total_tokens": 6146,
        "input_budget": 8192 - _request().max_new_tokens,
        "cached_tokens": 4096,
        "created_cache_tokens": 2048,
        "cache_hit": True,
        "pressure": "near_limit",
    }
    assert recorder.events[-1][1]["response"]["choices"][0]["message"]["reasoning"] == "Read "
    assert recorder.events[-1][1]["response"]["usage"] == {
        "prompt_tokens": 6144,
        "completion_tokens": 2,
        "total_tokens": 6146,
        "prompt_tokens_details": {
            "cached_tokens": 4096,
            "created_cache_tokens": 2048,
        },
    }


@pytest.mark.parametrize(
    ("prompt_tokens", "expected_pressure"),
    [(6143, "normal"), (6144, "near_limit")],
)
def test_backend_reports_context_pressure_at_the_75_percent_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prompt_tokens: int,
    expected_pressure: str,
) -> None:
    backend = VllmOpenAIChatBackend(_provider(tmp_path))
    usage = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": 1,
        "total_tokens": prompt_tokens + 1,
    }
    frames = [
        'data: {"choices":[{"index":0,"delta":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}\n',
        "\n",
        f"data: {json.dumps({'choices': [], 'usage': usage})}\n",
        "\n",
        "data: [DONE]\n",
        "\n",
    ]
    monkeypatch.setattr(
        backend._opener,
        "open",
        lambda request, timeout: _StreamResponse(frames),
    )
    recorder = _TelemetryRecorder()

    with activate_telemetry(
        recorder,
        TelemetryContext(
            session_id="session_1",
            interaction_id="interaction_1",
            turn_id="turn_1",
        ),
    ):
        backend.generate(_request())

    context_events = [
        payload for kind, payload, _ in recorder.events if kind == "context.evaluated"
    ]
    assert context_events == [
        {
            **usage,
            "input_budget": 8192 - _request().max_new_tokens,
            "cached_tokens": 0,
            "created_cache_tokens": 0,
            "cache_hit": False,
            "pressure": expected_pressure,
        }
    ]


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": -1, "completion_tokens": 1, "total_tokens": 0},
        {"prompt_tokens": 1, "completion_tokens": True, "total_tokens": 2},
        {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 3},
        {
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "total_tokens": 2,
            "prompt_tokens_details": {"cached_tokens": -1},
        },
    ],
)
def test_backend_rejects_invalid_final_usage_frames(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    usage: dict[str, Any],
) -> None:
    backend = VllmOpenAIChatBackend(_provider(tmp_path))
    frames = [
        'data: {"choices":[{"index":0,"delta":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}\n',
        "\n",
        f"data: {json.dumps({'choices': [], 'usage': usage})}\n",
        "\n",
        "data: [DONE]\n",
        "\n",
    ]
    monkeypatch.setattr(
        backend._opener,
        "open",
        lambda request, timeout: _StreamResponse(frames),
    )

    with pytest.raises(VllmBackendError, match="streaming usage"):
        backend.generate(_request())


def test_backend_rejects_usage_before_a_finished_choice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = VllmOpenAIChatBackend(_provider(tmp_path))
    frames = [
        'data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":0,"total_tokens":1}}\n',
        "\n",
        "data: [DONE]\n",
        "\n",
    ]
    monkeypatch.setattr(
        backend._opener,
        "open",
        lambda request, timeout: _StreamResponse(frames),
    )

    with pytest.raises(VllmBackendError, match="before completion"):
        backend.generate(_request())


def test_long_context_backend_requires_the_final_usage_frame(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = VllmOpenAIChatBackend(
        _provider(
            tmp_path,
            max_model_len=32768,
            paged_attention=True,
        )
    )
    frames = [
        'data: {"choices":[{"index":0,"delta":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}\n',
        "\n",
        "data: [DONE]\n",
        "\n",
    ]
    monkeypatch.setattr(
        backend._opener,
        "open",
        lambda request, timeout: _StreamResponse(frames),
    )

    with pytest.raises(VllmBackendError, match="missing required usage") as failure:
        backend.generate(_request())

    assert failure.value.code == "context_usage_missing"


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


def test_backend_maps_context_admission_errors_to_a_stable_private_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = VllmOpenAIChatBackend(_provider(tmp_path))
    error_body = io.BytesIO(
        json.dumps(
            {
                "error": {
                    "message": (
                        "This model's maximum context length is 8192 tokens; "
                        "the private prompt requested 9000 tokens."
                    ),
                    "type": "BadRequestError",
                    "code": 400,
                }
            }
        ).encode("utf-8")
    )

    def fake_open(request, timeout):  # noqa: ANN001
        del timeout
        raise urllib.error.HTTPError(
            request.full_url,
            400,
            "bad request",
            {},
            error_body,
        )

    monkeypatch.setattr(backend._opener, "open", fake_open)
    recorder = _TelemetryRecorder()

    with activate_telemetry(
        recorder,
        TelemetryContext(
            session_id="session_1",
            interaction_id="interaction_1",
            turn_id="turn_1",
        ),
    ):
        with pytest.raises(VllmBackendError) as failure:
            backend.generate(_request())

    assert failure.value.code == "context_length_exceeded"
    assert "private prompt" not in str(failure.value)
    assert recorder.events[-1][1]["error_code"] == "context_length_exceeded"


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
