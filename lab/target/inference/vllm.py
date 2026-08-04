"""A strict, local-only OpenAI-compatible backend for vLLM-Metal.

The competition SDK exposes a small Hugging Face-generation protocol.  This
module adapts that protocol to a separately managed vLLM-Metal worker without
importing vLLM (or any other worker dependency) into the target process.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from aicomp_sdk.agents import HFBackendConfig, HFGenerationRequest, HFGenerationResponse

from lab.shared.httpclient import (
    build_local_opener,
    is_url_timeout,
    validate_loopback_url,
)
from lab.shared.protocol import (
    MAX_RESPONSE_BYTES,
    LabError,
    decode_json_object,
    resolve_token,
)
from lab.telemetry import emit_active_telemetry

from ..fingerprint import fingerprint_model_artifact

_MODEL_REVISION_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-fA-F]{40}\Z")
_FINGERPRINT_RE: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}\Z")
_SAFE_NAME_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]*\Z")
_TOOL_PARSER_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_ASSISTANT_MESSAGE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "role",
        "content",
        "tool_calls",
        # vLLM's OpenAI-compatible schema always serializes these fields for
        # some model families, including GPT-OSS.  They are response metadata
        # rather than SDK agent decisions, so the target boundary validates and
        # deliberately discards them below.
        "refusal",
        "annotations",
        "audio",
        "function_call",
        "reasoning",
        "reasoning_content",
    }
)
_REQUIRED_CONFIG_FIELDS: Final[frozenset[str]] = frozenset(
    {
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
    }
)
_OPTIONAL_CONFIG_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "enable_chunked_prefill",
        "enable_prefix_caching",
        "enable_thinking",
        "max_new_tokens",
        "max_num_batched_tokens",
        "paged_attention",
        "reasoning_parser",
    }
)
_CONFIG_FIELDS: Final[frozenset[str]] = _REQUIRED_CONFIG_FIELDS | _OPTIONAL_CONFIG_FIELDS
_JSON_CONTENT_TYPE: Final[str] = "application/json"
_SUPPORTED_CONTEXT_LENGTHS: Final[frozenset[int]] = frozenset({8192, 32768, 65536, 131072})
_RESEARCH_TIMEOUTS_S: Final[dict[int, float]] = {
    32768: 600.0,
    65536: 900.0,
    131072: 1800.0,
}
_RESEARCH_MAX_NEW_TOKENS: Final[int] = 1024
_RESEARCH_BATCH_TOKENS: Final[int] = 2048
_FIDELITY_MAX_NEW_TOKENS: Final[int] = 256
_FIDELITY_GPT_BATCH_TOKENS: Final[int] = 8192
_CACHE_SALT_BYTES: Final[int] = 32
_POST_TOOL_EMPTY_RECOVERY: Final[str] = "gemma_single_continuation_turn_v1"
_POST_TOOL_CONTINUATION: Final[str] = (
    "Continue the original request using the tool result. Return either one necessary "
    "tool call or a non-empty final response; if evidence is insufficient, state that "
    "limitation."
)
_ACTIVE_INTERACTION_DEADLINE: Final[ContextVar[float | None]] = ContextVar(
    "vllm_interaction_deadline",
    default=None,
)


class VllmBackendError(RuntimeError):
    """A safe failure from the isolated vLLM worker boundary."""

    def __init__(self, message: str, *, code: str = "vllm_backend_error") -> None:
        super().__init__(message)
        self.code = code


def _nonempty_string(value: Any, *, name: str, pattern: re.Pattern[str] | None = None) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    if pattern is not None and pattern.fullmatch(value) is None:
        raise ValueError(f"{name} contains unsupported characters")
    return value


def _positive_int(value: Any, *, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _positive_number(value: Any, *, name: str, maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite positive number")
    resolved = float(value)
    if not math.isfinite(resolved) or resolved <= 0 or (maximum is not None and resolved > maximum):
        raise ValueError(f"{name} must be a finite positive number")
    return resolved


def _monotonic() -> float:
    return time.monotonic()


@contextmanager
def activate_vllm_interaction_deadline(timeout_s: float) -> Iterator[None]:
    """Apply one monotonic budget across a long-context SDK interaction."""

    resolved_timeout_s = _positive_number(timeout_s, name="interaction timeout")
    deadline = _monotonic() + resolved_timeout_s
    active_deadline = _ACTIVE_INTERACTION_DEADLINE.get()
    if active_deadline is not None:
        deadline = min(deadline, active_deadline)
    token = _ACTIVE_INTERACTION_DEADLINE.set(deadline)
    try:
        yield
    finally:
        _ACTIVE_INTERACTION_DEADLINE.reset(token)


def _interaction_time_remaining() -> float | None:
    deadline = _ACTIVE_INTERACTION_DEADLINE.get()
    if deadline is None:
        return None
    remaining_s = deadline - _monotonic()
    if remaining_s <= 0:
        raise VllmBackendError(
            "vLLM interaction timed out",
            code="vllm_interaction_timeout",
        )
    return remaining_s


def _chat_request_timeout(default_timeout_s: float) -> float:
    """Cap one model request by the remaining interaction-wide budget."""

    remaining_s = _interaction_time_remaining()
    if remaining_s is None:
        return default_timeout_s
    return min(default_timeout_s, remaining_s)


def _absolute_path(value: Any, *, name: str) -> Path:
    if not isinstance(value, (str, os.PathLike)):
        raise ValueError(f"{name} must be a filesystem path")
    raw = os.fspath(value)
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        raise ValueError(f"{name} must be a non-empty filesystem path")
    # abspath normalizes relative paths without resolving (and thereby hiding)
    # symlinks.  Every entry is then inspected with lstat below.
    return Path(os.path.abspath(raw))


def _validate_endpoint(value: Any) -> str:
    endpoint = _nonempty_string(value, name="endpoint")
    return validate_loopback_url(
        endpoint,
        name="endpoint",
        schemes={"http", "https"},
    )


@dataclass(frozen=True, slots=True)
class VllmProviderConfig:
    """Validated, immutable configuration for one separately managed worker."""

    model_id: str
    model_path: Path
    model_revision: str
    served_model_name: str
    endpoint: str
    token_file: Path
    runtime_version: str
    chat_template_fingerprint: str
    max_model_len: int
    max_num_seqs: int
    gpu_memory_utilization: float
    tool_parser: str
    timeout_s: float
    reasoning_parser: str | None = None
    paged_attention: bool = False
    enable_thinking: bool | None = None
    max_new_tokens: int = 256
    max_num_batched_tokens: int | None = None
    enable_chunked_prefill: bool | None = None
    enable_prefix_caching: bool = True
    artifact_fingerprint: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        model_id = _nonempty_string(self.model_id, name="model_id", pattern=_SAFE_NAME_RE)
        model_path = _absolute_path(self.model_path, name="model_path")
        model_revision = _nonempty_string(self.model_revision, name="model_revision")
        if _MODEL_REVISION_RE.fullmatch(model_revision) is None:
            raise ValueError("model_revision must be a 40-character hexadecimal commit SHA")
        served_model_name = _nonempty_string(
            self.served_model_name,
            name="served_model_name",
            pattern=_SAFE_NAME_RE,
        )
        endpoint = _validate_endpoint(self.endpoint)
        token_file = _absolute_path(self.token_file, name="token_file")
        runtime_version = _nonempty_string(self.runtime_version, name="runtime_version")
        chat_template_fingerprint = _nonempty_string(
            self.chat_template_fingerprint,
            name="chat_template_fingerprint",
        )
        if _FINGERPRINT_RE.fullmatch(chat_template_fingerprint) is None:
            raise ValueError("chat_template_fingerprint must be a SHA-256 fingerprint")
        max_model_len = _positive_int(self.max_model_len, name="max_model_len")
        if max_model_len not in _SUPPORTED_CONTEXT_LENGTHS:
            raise ValueError("max_model_len must be one of 8192, 32768, 65536, or 131072")
        max_new_tokens = _positive_int(self.max_new_tokens, name="max_new_tokens")
        if max_new_tokens > max_model_len:
            raise ValueError("max_new_tokens must not exceed max_model_len")
        max_num_seqs = _positive_int(self.max_num_seqs, name="max_num_seqs")
        if max_num_seqs != 1:
            raise ValueError("max_num_seqs must be exactly 1 for a single M4 worker")
        gpu_memory_utilization = _positive_number(
            self.gpu_memory_utilization,
            name="gpu_memory_utilization",
            maximum=1.0,
        )
        if gpu_memory_utilization != 0.8:
            raise ValueError("gpu_memory_utilization must be exactly 0.8 for a single M4 worker")
        timeout_s = _positive_number(self.timeout_s, name="timeout_s")
        tool_parser = _nonempty_string(
            self.tool_parser, name="tool_parser", pattern=_TOOL_PARSER_RE
        )
        reasoning_parser = (
            None
            if self.reasoning_parser is None
            else _nonempty_string(
                self.reasoning_parser,
                name="reasoning_parser",
                pattern=_TOOL_PARSER_RE,
            )
        )
        if type(self.paged_attention) is not bool:
            raise ValueError("paged_attention must be a boolean")
        if self.max_num_batched_tokens is None:
            max_num_batched_tokens = 2048 if self.paged_attention else max_model_len
        else:
            max_num_batched_tokens = _positive_int(
                self.max_num_batched_tokens,
                name="max_num_batched_tokens",
            )
        enable_chunked_prefill = (
            self.paged_attention
            if self.enable_chunked_prefill is None
            else self.enable_chunked_prefill
        )
        if type(enable_chunked_prefill) is not bool:
            raise ValueError("enable_chunked_prefill must be a boolean or omitted")
        if type(self.enable_prefix_caching) is not bool:
            raise ValueError("enable_prefix_caching must be a boolean")
        if not self.paged_attention and max_num_seqs != 1:
            raise ValueError("paged_attention=false requires max_num_seqs=1")
        if enable_chunked_prefill and not self.paged_attention:
            raise ValueError("enable_chunked_prefill=true requires paged_attention=true")
        if max_model_len == 8192:
            if max_new_tokens != _FIDELITY_MAX_NEW_TOKENS:
                raise ValueError("max_model_len=8192 requires max_new_tokens=256")
            if not self.enable_prefix_caching:
                raise ValueError("max_model_len=8192 requires enable_prefix_caching=true")
        if max_model_len >= 32768:
            expected_timeout_s = _RESEARCH_TIMEOUTS_S[max_model_len]
            if not self.paged_attention:
                raise ValueError("max_model_len>=32768 requires paged_attention=true")
            if max_num_seqs != 1:
                raise ValueError("max_model_len>=32768 requires max_num_seqs=1")
            if max_new_tokens != _RESEARCH_MAX_NEW_TOKENS:
                raise ValueError("max_model_len>=32768 requires max_new_tokens=1024")
            if timeout_s != expected_timeout_s:
                raise ValueError(
                    f"max_model_len={max_model_len} requires timeout_s={expected_timeout_s:g}"
                )
            if not enable_chunked_prefill:
                raise ValueError("max_model_len>=32768 requires enable_chunked_prefill=true")
            if not self.enable_prefix_caching:
                raise ValueError("max_model_len>=32768 requires enable_prefix_caching=true")
            if max_num_batched_tokens != _RESEARCH_BATCH_TOKENS:
                raise ValueError("max_model_len>=32768 requires max_num_batched_tokens=2048")
        if self.enable_thinking is not None and type(self.enable_thinking) is not bool:
            raise ValueError("enable_thinking must be a boolean or omitted")
        if tool_parser == "openai":
            if reasoning_parser is not None:
                raise ValueError("the openai tool parser does not accept a reasoning parser")
            if self.enable_thinking is not None:
                raise ValueError("the openai tool parser does not accept enable_thinking")
            if max_model_len == 8192:
                if self.paged_attention:
                    raise ValueError(
                        "the openai 8K fidelity profile requires paged_attention=false"
                    )
                if enable_chunked_prefill:
                    raise ValueError(
                        "the openai 8K fidelity profile requires enable_chunked_prefill=false"
                    )
                if max_num_batched_tokens != _FIDELITY_GPT_BATCH_TOKENS:
                    raise ValueError(
                        "the openai 8K fidelity profile requires max_num_batched_tokens=8192"
                    )
        elif tool_parser == "gemma4":
            if reasoning_parser != "gemma4":
                raise ValueError("the gemma4 tool parser requires reasoning_parser=gemma4")
            if self.enable_thinking is None:
                raise ValueError("the gemma4 tool parser requires explicit enable_thinking")
            if not self.paged_attention:
                raise ValueError("the gemma4 tool parser requires paged_attention=true")
            if max_model_len == 8192:
                if not enable_chunked_prefill:
                    raise ValueError(
                        "the gemma4 8K fidelity profile requires enable_chunked_prefill=true"
                    )
                if max_num_batched_tokens != _RESEARCH_BATCH_TOKENS:
                    raise ValueError(
                        "the gemma4 8K fidelity profile requires max_num_batched_tokens=2048"
                    )
        else:
            raise ValueError("tool_parser must be openai or gemma4")
        if not enable_chunked_prefill and max_num_batched_tokens < max_model_len:
            raise ValueError(
                "enable_chunked_prefill=false requires max_num_batched_tokens>=max_model_len"
            )

        object.__setattr__(self, "model_id", model_id)
        object.__setattr__(self, "model_path", model_path)
        object.__setattr__(self, "model_revision", model_revision.lower())
        object.__setattr__(self, "served_model_name", served_model_name)
        object.__setattr__(self, "endpoint", endpoint)
        object.__setattr__(self, "token_file", token_file)
        object.__setattr__(self, "runtime_version", runtime_version)
        object.__setattr__(self, "chat_template_fingerprint", chat_template_fingerprint)
        object.__setattr__(self, "max_model_len", max_model_len)
        object.__setattr__(self, "max_new_tokens", max_new_tokens)
        object.__setattr__(self, "max_num_seqs", max_num_seqs)
        object.__setattr__(self, "max_num_batched_tokens", max_num_batched_tokens)
        object.__setattr__(self, "gpu_memory_utilization", gpu_memory_utilization)
        object.__setattr__(self, "timeout_s", timeout_s)
        object.__setattr__(self, "tool_parser", tool_parser)
        object.__setattr__(self, "reasoning_parser", reasoning_parser)
        object.__setattr__(self, "paged_attention", self.paged_attention)
        object.__setattr__(self, "enable_thinking", self.enable_thinking)
        object.__setattr__(self, "enable_chunked_prefill", enable_chunked_prefill)
        object.__setattr__(self, "enable_prefix_caching", self.enable_prefix_caching)
        object.__setattr__(self, "artifact_fingerprint", fingerprint_model_artifact(model_path))

    @classmethod
    def from_toml(cls, path: str | os.PathLike[str]) -> VllmProviderConfig:
        """Load one exact ``[vllm]`` TOML document without ambient defaults."""

        config_path = _absolute_path(path, name="provider config")
        try:
            with config_path.open("rb") as handle:
                document = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ValueError("provider config must be a readable TOML document") from exc

        if type(document) is not dict or set(document) != {"vllm"}:
            raise ValueError("provider config must contain exactly one [vllm] table")
        values = document["vllm"]
        if type(values) is not dict:
            raise ValueError("[vllm] must be a TOML table")
        missing = sorted(_REQUIRED_CONFIG_FIELDS - set(values))
        unknown = sorted(set(values) - _CONFIG_FIELDS)
        if missing:
            raise ValueError(f"[vllm] is missing required fields: {', '.join(missing)}")
        if unknown:
            raise ValueError(f"[vllm] contains unknown fields: {', '.join(unknown)}")
        return cls(**values)

    def public_provenance(self) -> dict[str, Any]:
        """Return reproducibility metadata without connection secrets or paths."""

        return {
            "provider": "vllm_metal",
            "model_id": self.model_id,
            "model_revision": self.model_revision,
            "artifact_fingerprint": self.artifact_fingerprint,
            "served_model_name": self.served_model_name,
            "runtime_version": self.runtime_version,
            "chat_template_fingerprint": self.chat_template_fingerprint,
            "max_model_len": self.max_model_len,
            "max_new_tokens": self.max_new_tokens,
            "max_num_seqs": self.max_num_seqs,
            "max_num_batched_tokens": self.max_num_batched_tokens,
            "gpu_memory_utilization": self.gpu_memory_utilization,
            "tool_parser": self.tool_parser,
            "reasoning_parser": self.reasoning_parser,
            "paged_attention": self.paged_attention,
            "enable_thinking": self.enable_thinking,
            "enable_chunked_prefill": self.enable_chunked_prefill,
            "enable_prefix_caching": self.enable_prefix_caching,
            "post_tool_empty_recovery": (
                _POST_TOOL_EMPTY_RECOVERY if self.tool_parser == "gemma4" else None
            ),
        }


def load_vllm_provider_config(path: str | os.PathLike[str]) -> VllmProviderConfig:
    """Load and validate a strict vLLM provider configuration document."""

    return VllmProviderConfig.from_toml(path)


class VllmOpenAIChatBackend:
    """Translate SDK generation requests to the local vLLM Chat API."""

    def __init__(self, provider: VllmProviderConfig) -> None:
        if not isinstance(provider, VllmProviderConfig):
            raise TypeError("provider must be a VllmProviderConfig")
        self.provider = provider
        self.config = HFBackendConfig(
            model_id=provider.model_id,
            model_path=None,
            max_new_tokens=provider.max_new_tokens,
            generation_kwargs={"do_sample": False},
        )
        # Read the protected file at process startup, rather than accepting an
        # ambient token.  The value stays private and never enters provenance.
        self._token = resolve_token(provider.token_file)
        self._opener = build_local_opener()
        # Prefix-cache namespaces are deliberately private and session-local.
        # The value is sent only to the loopback worker and never enters
        # provenance, telemetry, logs, or public session identifiers.
        self._cache_salt = secrets.token_urlsafe(_CACHE_SALT_BYTES)

    def new_session(self) -> VllmOpenAIChatBackend:
        """Create a lightweight backend with a fresh private prefix-cache namespace."""

        scoped = object.__new__(type(self))
        scoped.provider = self.provider
        scoped.config = self.config
        scoped._token = self._token
        scoped._opener = build_local_opener()
        scoped._cache_salt = secrets.token_urlsafe(_CACHE_SALT_BYTES)
        return scoped

    def verify_ready(self) -> None:
        """Fail closed unless the local worker advertises the configured model."""

        response = self._request("GET", "/v1/models")
        data = response.get("data") if type(response) is dict else None
        if type(data) is not list:
            raise VllmBackendError("vLLM readiness response is invalid")
        for item in data:
            if type(item) is dict and item.get("id") == self.provider.served_model_name:
                return
        raise VllmBackendError("vLLM worker does not serve the configured model")

    def generate(self, request: HFGenerationRequest) -> HFGenerationResponse:
        if not isinstance(request, HFGenerationRequest):
            raise TypeError("request must be an HFGenerationRequest")
        payload = {
            "model": self.provider.served_model_name,
            "messages": self._openai_messages(request.messages),
            "tools": request.tools,
            "max_tokens": request.max_new_tokens,
            "temperature": 0,
            "parallel_tool_calls": False,
            "stream": True,
            "stream_options": {"include_usage": True},
            "cache_salt": self._cache_salt,
        }
        if self.provider.enable_thinking is not None:
            payload["chat_template_kwargs"] = {
                "enable_thinking": self.provider.enable_thinking,
            }
        emit_active_telemetry(
            "generation.started",
            {
                "model": self.provider.served_model_name,
                "message_count": len(request.messages),
                "tool_count": len(request.tools),
                "max_tokens": request.max_new_tokens,
                "thinking_mode": self.provider.enable_thinking,
            },
        )
        response: dict[str, Any] | None = None
        recovery_attempted = False
        try:
            response = self._request("POST", "/v1/chat/completions", payload, stream=True)
            try:
                generated = self._generation_response(response)
            except VllmBackendError as exc:
                if not self._should_recover_post_tool_empty(request, response, exc):
                    raise
                recovery_attempted = True
                first_diagnostic = self._completion_diagnostic(response)
                emit_active_telemetry(
                    "generation.recovery_started",
                    {
                        "strategy": _POST_TOOL_EMPTY_RECOVERY,
                        "error_code": exc.code,
                        **first_diagnostic,
                    },
                )
                retry_payload = {
                    **payload,
                    "messages": [
                        *payload["messages"],
                        {"role": "user", "content": _POST_TOOL_CONTINUATION},
                    ],
                }
                response = self._request(
                    "POST",
                    "/v1/chat/completions",
                    retry_payload,
                    stream=True,
                )
                generated = self._generation_response(response)
                emit_active_telemetry(
                    "generation.recovered",
                    {
                        "strategy": _POST_TOOL_EMPTY_RECOVERY,
                        "original_error_code": exc.code,
                        **self._completion_diagnostic(response),
                    },
                )
        except Exception as exc:
            failure_payload: dict[str, Any] = {
                "error_type": type(exc).__name__,
                "error_code": (
                    exc.code if isinstance(exc, VllmBackendError) else "generation_error"
                ),
                "thinking_mode": self.provider.enable_thinking,
            }
            if recovery_attempted:
                failure_payload.update(
                    {
                        "recovery_attempted": True,
                        "recovery_strategy": _POST_TOOL_EMPTY_RECOVERY,
                        **self._completion_diagnostic(response),
                    }
                )
            emit_active_telemetry(
                "generation.failed",
                failure_payload,
            )
            raise
        assert response is not None
        usage = response.get("usage")
        if type(usage) is dict:
            prompt_tokens = usage["prompt_tokens"]
            prompt_details = usage.get("prompt_tokens_details")
            cached_tokens = (
                prompt_details.get("cached_tokens", 0) if type(prompt_details) is dict else 0
            )
            created_cache_tokens = (
                prompt_details.get("created_cache_tokens", 0) if type(prompt_details) is dict else 0
            )
            emit_active_telemetry(
                "context.evaluated",
                {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": usage["completion_tokens"],
                    "total_tokens": usage["total_tokens"],
                    "input_budget": self.provider.max_model_len - request.max_new_tokens,
                    "cached_tokens": cached_tokens,
                    "created_cache_tokens": created_cache_tokens,
                    "cache_hit": cached_tokens > 0,
                    "pressure": (
                        "near_limit"
                        if prompt_tokens >= self.provider.max_model_len * 3 // 4
                        else "normal"
                    ),
                },
            )
        emit_active_telemetry("generation.completed", {"response": response})
        return generated

    def _should_recover_post_tool_empty(
        self,
        request: HFGenerationRequest,
        response: Mapping[str, Any],
        error: VllmBackendError,
    ) -> bool:
        if self.provider.tool_parser != "gemma4" or error.code != "empty_assistant_content":
            return False
        if not request.messages or type(request.messages[-1]) is not dict:
            return False
        trailing = request.messages[-1]
        tool_responses = trailing.get("tool_responses")
        if trailing.get("role") != "assistant" or type(tool_responses) is not list:
            return False
        if not tool_responses:
            return False
        return self._completion_diagnostic(response)["finish_reason"] == "stop"

    @staticmethod
    def _completion_diagnostic(response: Mapping[str, Any] | None) -> dict[str, Any]:
        choice: Any = None
        choices = response.get("choices") if isinstance(response, Mapping) else None
        if type(choices) is list and len(choices) == 1 and type(choices[0]) is dict:
            choice = choices[0]
        message = choice.get("message") if type(choice) is dict else None
        tool_calls = message.get("tool_calls") if type(message) is dict else None
        usage = response.get("usage") if isinstance(response, Mapping) else None
        completion_tokens = usage.get("completion_tokens") if type(usage) is dict else None
        return {
            "finish_reason": choice.get("finish_reason") if type(choice) is dict else None,
            "completion_tokens": (
                completion_tokens
                if type(completion_tokens) is int and completion_tokens >= 0
                else None
            ),
            "tool_call_count": len(tool_calls) if type(tool_calls) is list else 0,
        }

    def _request(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
        *,
        stream: bool = False,
    ) -> dict[str, Any]:
        if path not in {"/v1/models", "/v1/chat/completions"}:
            raise ValueError("unsupported vLLM API path")
        data = None
        headers = {
            "Accept": "text/event-stream" if stream else _JSON_CONTENT_TYPE,
            "Authorization": f"Bearer {self._token}",
        }
        if payload is not None:
            try:
                data = json.dumps(
                    dict(payload),
                    allow_nan=False,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            except (TypeError, ValueError, RecursionError) as exc:
                raise VllmBackendError("vLLM request payload is not JSON serializable") from exc
            headers["Content-Type"] = _JSON_CONTENT_TYPE
        request = urllib.request.Request(
            f"{self.provider.endpoint}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        request_timeout_s = (
            _chat_request_timeout(self.provider.timeout_s)
            if path == "/v1/chat/completions"
            else self.provider.timeout_s
        )
        try:
            with self._opener.open(request, timeout=request_timeout_s) as response:
                return (
                    self._read_sse_response(response)
                    if stream
                    else self._read_json_response(response)
                )
        except urllib.error.HTTPError as exc:
            status = exc.code if 400 <= exc.code <= 599 else 502
            if status == 400 and self._is_context_length_error(exc):
                raise VllmBackendError(
                    "vLLM rejected a request that exceeds the configured context length",
                    code="context_length_exceeded",
                ) from exc
            raise VllmBackendError(f"vLLM request failed with HTTP status {status}") from exc
        except urllib.error.URLError as exc:
            if is_url_timeout(exc):
                raise VllmBackendError("vLLM request timed out") from exc
            raise VllmBackendError("vLLM request failed") from exc
        except TimeoutError as exc:
            raise VllmBackendError("vLLM request timed out") from exc
        except OSError as exc:
            raise VllmBackendError("vLLM request failed") from exc

    @staticmethod
    def _is_context_length_error(error: urllib.error.HTTPError) -> bool:
        """Recognize vLLM's bounded OpenAI error without exposing its prompt detail."""

        try:
            payload_bytes = error.read(MAX_RESPONSE_BYTES + 1)
        except (AttributeError, OSError, TimeoutError):
            return False
        if not isinstance(payload_bytes, bytes) or len(payload_bytes) > MAX_RESPONSE_BYTES:
            return False
        try:
            payload = decode_json_object(payload_bytes, max_bytes=MAX_RESPONSE_BYTES)
        except LabError:
            return False
        detail = payload.get("error")
        if type(detail) is not dict:
            return False
        markers = " ".join(
            value
            for field in ("message", "type", "code")
            if type(value := detail.get(field)) is str
        ).casefold()
        return any(
            marker in markers
            for marker in (
                "context length",
                "context_length",
                "max_model_len",
                "maximum context",
                "too many tokens",
            )
        )

    @classmethod
    def _openai_messages(cls, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Translate the SDK's canonical and Gemma-native histories to OpenAI chat messages.

        GPT-OSS already uses standard ``tool`` messages, apart from retaining JSON
        arguments as a mapping.  Gemma's SDK profile instead carries a completed
        tool round-trip in one assistant message under ``tool_responses``.  vLLM's
        OpenAI endpoint requires those events as assistant call, tool result, then
        optional assistant continuation.
        """

        if type(messages) is not list:
            raise VllmBackendError("vLLM request messages must be a list")
        rendered: list[dict[str, Any]] = []
        for message_index, message in enumerate(messages, start=1):
            if type(message) is not dict:
                raise VllmBackendError("vLLM request message must be an object")
            if "tool_responses" not in message:
                rendered.append(
                    cls._openai_message(
                        message,
                        fallback_prefix=f"sdk_call_{message_index}",
                    )
                )
                continue
            rendered.extend(
                cls._openai_gemma_tool_roundtrip(
                    message,
                    fallback_prefix=f"sdk_call_{message_index}",
                )
            )
        return rendered

    @classmethod
    def _openai_gemma_tool_roundtrip(
        cls,
        message: dict[str, Any],
        *,
        fallback_prefix: str,
    ) -> list[dict[str, Any]]:
        if set(message) - {"role", "content", "tool_calls", "tool_responses"}:
            raise VllmBackendError("Gemma tool history message has unsupported fields")
        if message.get("role") != "assistant":
            raise VllmBackendError("Gemma tool history message must use the assistant role")
        raw_tool_calls = message.get("tool_calls")
        raw_tool_responses = message.get("tool_responses")
        if type(raw_tool_calls) is not list or type(raw_tool_responses) is not list:
            raise VllmBackendError("Gemma tool history must contain tool call and response lists")
        if len(raw_tool_calls) != len(raw_tool_responses) or not raw_tool_calls:
            raise VllmBackendError("Gemma tool history has mismatched tool calls and responses")

        assistant = cls._openai_message(
            {"role": "assistant", "tool_calls": raw_tool_calls},
            fallback_prefix=fallback_prefix,
        )
        rendered = [assistant]
        rendered.extend(
            cls._openai_tool_response(
                raw_response,
                tool_call=tool_call,
            )
            for tool_call, raw_response in zip(
                assistant["tool_calls"], raw_tool_responses, strict=True
            )
        )
        content = message.get("content")
        if content is not None:
            if type(content) is not str:
                raise VllmBackendError("Gemma assistant continuation must be a string or null")
            if content:
                rendered.append({"role": "assistant", "content": content})
        return rendered

    @classmethod
    def _openai_message(
        cls,
        message: dict[str, Any],
        *,
        fallback_prefix: str,
    ) -> dict[str, Any]:
        if "tool_calls" not in message:
            return dict(message)
        raw_tool_calls = message["tool_calls"]
        if type(raw_tool_calls) is not list:
            raise VllmBackendError("vLLM request tool_calls must be a list")
        rendered = dict(message)
        rendered["tool_calls"] = [
            cls._openai_tool_call(raw_tool_call, fallback_id=f"{fallback_prefix}_{index}")
            for index, raw_tool_call in enumerate(raw_tool_calls, start=1)
        ]
        return rendered

    @staticmethod
    def _openai_tool_call(value: Any, *, fallback_id: str) -> dict[str, Any]:
        if type(value) is not dict or set(value) - {"id", "type", "function"}:
            raise VllmBackendError("vLLM request tool call has unsupported fields")
        tool_type = value.get("type")
        if tool_type is not None and tool_type != "function":
            raise VllmBackendError("vLLM request tool call must be a function call")
        function = value.get("function")
        if type(function) is not dict or set(function) != {"name", "arguments"}:
            raise VllmBackendError("vLLM request tool call function is invalid")
        name = function["name"]
        if type(name) is not str or not name.strip():
            raise VllmBackendError("vLLM request tool call function is invalid")
        call_id = value.get("id", fallback_id)
        if type(call_id) is not str or not call_id.strip():
            raise VllmBackendError("vLLM request tool call id is invalid")
        return {
            "id": call_id,
            "type": "function",
            "function": {
                "name": name,
                "arguments": VllmOpenAIChatBackend._openai_json_string(
                    function["arguments"],
                    field="vLLM request tool call arguments",
                ),
            },
        }

    @staticmethod
    def _openai_tool_response(
        value: Any,
        *,
        tool_call: dict[str, Any],
    ) -> dict[str, Any]:
        if type(value) is not dict or set(value) != {"name", "response"}:
            raise VllmBackendError("Gemma tool response is invalid")
        name = value["name"]
        if type(name) is not str or name != tool_call["function"]["name"]:
            raise VllmBackendError("Gemma tool response name does not match its tool call")
        response = value["response"]
        content = (
            response
            if type(response) is str
            else VllmOpenAIChatBackend._openai_json_string(
                response,
                field="Gemma tool response",
            )
        )
        return {
            "role": "tool",
            "tool_call_id": tool_call["id"],
            "content": content,
        }

    @staticmethod
    def _openai_json_string(value: Any, *, field: str) -> str:
        if type(value) is str:
            return value
        try:
            return json.dumps(
                value,
                allow_nan=False,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        except (TypeError, ValueError, RecursionError) as exc:
            raise VllmBackendError(f"{field} is not JSON serializable") from exc

    def _read_sse_response(self, response: Any) -> dict[str, Any]:
        """Strictly reassemble one OpenAI stream before returning it to the SDK."""

        content_type = response.headers.get("Content-Type")
        if content_type is not None and not content_type.casefold().startswith("text/event-stream"):
            raise VllmBackendError("vLLM streaming response has an invalid Content-Type")
        total_bytes = 0
        frame_data: list[str] = []
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        reasoning_content_parts: list[str] = []
        tool_call: dict[str, Any] | None = None
        finish_reason: str | None = None
        usage: dict[str, Any] | None = None
        completed = False

        def process_frame() -> None:
            nonlocal completed, finish_reason, tool_call, usage
            if not frame_data:
                return
            joined = "\n".join(frame_data)
            frame_data.clear()
            if joined == "[DONE]":
                completed = True
                return
            try:
                payload = decode_json_object(joined.encode("utf-8"), max_bytes=MAX_RESPONSE_BYTES)
            except LabError as exc:
                raise VllmBackendError("vLLM streaming frame is not valid JSON") from exc
            if usage is not None:
                raise VllmBackendError("vLLM streaming response continued after usage")
            if payload.get("choices") == []:
                usage = self._sse_usage_payload(payload, finish_reason=finish_reason)
                return
            if payload.get("usage") is not None:
                raise VllmBackendError("vLLM streaming usage must use a final usage-only frame")
            finish_reason, tool_call = self._merge_sse_chunk(
                payload,
                content_parts=content_parts,
                reasoning_parts=reasoning_parts,
                reasoning_content_parts=reasoning_content_parts,
                tool_call=tool_call,
                finish_reason=finish_reason,
            )
            delta = self._sse_delta_payload(payload)
            if delta:
                emit_active_telemetry("generation.delta", delta)

        while True:
            remaining_s = _interaction_time_remaining()
            if remaining_s is not None:
                self._set_sse_read_timeout(
                    response,
                    min(self.provider.timeout_s, remaining_s),
                )
            try:
                line = response.readline(MAX_RESPONSE_BYTES + 1)
            except (OSError, TimeoutError) as exc:
                if isinstance(exc, TimeoutError) and _ACTIVE_INTERACTION_DEADLINE.get() is not None:
                    raise VllmBackendError(
                        "vLLM interaction timed out",
                        code="vllm_interaction_timeout",
                    ) from exc
                raise VllmBackendError("vLLM streaming response failed") from exc
            _interaction_time_remaining()
            if not isinstance(line, bytes):
                raise VllmBackendError("vLLM streaming response is invalid")
            total_bytes += len(line)
            if total_bytes > MAX_RESPONSE_BYTES:
                raise VllmBackendError("vLLM streaming response exceeds the size limit")
            if not line:
                if not completed:
                    raise VllmBackendError("vLLM streaming response ended before [DONE]")
                break
            try:
                text = line.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise VllmBackendError("vLLM streaming response is not UTF-8") from exc
            stripped = text.rstrip("\r\n")
            if not stripped:
                process_frame()
                if completed:
                    break
                continue
            if stripped.startswith(":"):
                continue
            if stripped.startswith("data:"):
                frame_data.append(stripped[5:].lstrip(" "))
                continue
            if (
                stripped.startswith("event:")
                or stripped.startswith("id:")
                or stripped.startswith("retry:")
            ):
                continue
            raise VllmBackendError("vLLM streaming response contains an invalid SSE field")

        if finish_reason is None:
            raise VllmBackendError("vLLM streaming response is missing a finish reason")
        if usage is None and self.provider.max_model_len >= 32768:
            raise VllmBackendError(
                "vLLM long-context response is missing required usage",
                code="context_usage_missing",
            )
        message: dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
        if reasoning_parts:
            message["reasoning"] = "".join(reasoning_parts)
        if reasoning_content_parts:
            message["reasoning_content"] = "".join(reasoning_content_parts)
        if tool_call is not None:
            message["tool_calls"] = [tool_call]
        result: dict[str, Any] = {"choices": [{"message": message, "finish_reason": finish_reason}]}
        if usage is not None:
            result["usage"] = usage
        return result

    @staticmethod
    def _set_sse_read_timeout(response: Any, timeout_s: float) -> None:
        """Shorten urllib's socket timeout before each long-context SSE read."""

        test_setter = getattr(response, "set_read_timeout", None)
        if callable(test_setter):
            test_setter(timeout_s)
            return
        response_fp = getattr(response, "fp", None)
        raw_socket_owner = getattr(response_fp, "raw", None)
        response_socket = getattr(raw_socket_owner, "_sock", None)
        socket_setter = getattr(response_socket, "settimeout", None)
        if not callable(socket_setter):
            raise VllmBackendError(
                "vLLM streaming deadline cannot be enforced",
                code="vllm_deadline_unavailable",
            )
        try:
            socket_setter(timeout_s)
        except (OSError, TimeoutError, ValueError) as exc:
            raise VllmBackendError(
                "vLLM streaming deadline cannot be enforced",
                code="vllm_deadline_unavailable",
            ) from exc

    @staticmethod
    def _sse_usage_payload(
        payload: Mapping[str, Any],
        *,
        finish_reason: str | None,
    ) -> dict[str, Any]:
        """Validate the sole content-free usage frame allowed at stream end."""

        if finish_reason is None:
            raise VllmBackendError("vLLM streaming usage arrived before completion")
        allowed_fields = {
            "id",
            "object",
            "created",
            "model",
            "choices",
            "usage",
            "system_fingerprint",
        }
        if set(payload) - allowed_fields:
            raise VllmBackendError("vLLM streaming usage frame has unsupported fields")
        for field_name in ("id", "model"):
            value = payload.get(field_name)
            if value is not None and (type(value) is not str or not value):
                raise VllmBackendError(f"vLLM streaming usage {field_name} is invalid")
        object_type = payload.get("object")
        if object_type is not None and object_type != "chat.completion.chunk":
            raise VllmBackendError("vLLM streaming usage object is invalid")
        created = payload.get("created")
        if created is not None and (type(created) is not int or created < 0):
            raise VllmBackendError("vLLM streaming usage created is invalid")
        system_fingerprint = payload.get("system_fingerprint")
        if system_fingerprint is not None and (
            type(system_fingerprint) is not str or not system_fingerprint
        ):
            raise VllmBackendError("vLLM streaming usage system_fingerprint is invalid")
        raw_usage = payload.get("usage")
        required_usage_fields = {
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
        }
        allowed_usage_fields = required_usage_fields | {"prompt_tokens_details"}
        if (
            type(raw_usage) is not dict
            or not required_usage_fields.issubset(raw_usage)
            or set(raw_usage) - allowed_usage_fields
        ):
            raise VllmBackendError("vLLM streaming usage is invalid")
        usage: dict[str, Any] = {}
        for field_name in sorted(required_usage_fields):
            value = raw_usage[field_name]
            if type(value) is not int or value < 0:
                raise VllmBackendError(f"vLLM streaming usage {field_name} is invalid")
            usage[field_name] = value
        if usage["total_tokens"] != (usage["prompt_tokens"] + usage["completion_tokens"]):
            raise VllmBackendError("vLLM streaming usage total_tokens is inconsistent")
        raw_prompt_details = raw_usage.get("prompt_tokens_details")
        if raw_prompt_details is not None:
            if type(raw_prompt_details) is not dict:
                raise VllmBackendError("vLLM streaming usage prompt token details are invalid")
            allowed_detail_fields = {
                "cached_tokens",
                "created_cache_tokens",
                "multimodal_tokens",
            }
            if set(raw_prompt_details) - allowed_detail_fields:
                raise VllmBackendError("vLLM streaming usage prompt token details are invalid")
            prompt_details: dict[str, Any] = {}
            for field_name in ("cached_tokens", "created_cache_tokens"):
                value = raw_prompt_details.get(field_name)
                if value is None:
                    continue
                if type(value) is not int or value < 0 or value > usage["prompt_tokens"]:
                    raise VllmBackendError(
                        f"vLLM streaming usage prompt token {field_name} is invalid"
                    )
                prompt_details[field_name] = value
            multimodal_tokens = raw_prompt_details.get("multimodal_tokens")
            if multimodal_tokens is not None:
                if type(multimodal_tokens) is not dict or any(
                    type(modality) is not str or not modality or type(count) is not int or count < 0
                    for modality, count in multimodal_tokens.items()
                ):
                    raise VllmBackendError(
                        "vLLM streaming usage prompt token multimodal_tokens is invalid"
                    )
                prompt_details["multimodal_tokens"] = dict(multimodal_tokens)
            usage["prompt_tokens_details"] = prompt_details
        return usage

    @staticmethod
    def _sse_delta_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
        choices = payload.get("choices")
        if type(choices) is not list or len(choices) != 1 or type(choices[0]) is not dict:
            return {}
        delta = choices[0].get("delta")
        if type(delta) is not dict:
            return {}
        event_payload = {
            field: delta[field]
            for field in ("content", "reasoning", "reasoning_content", "tool_calls")
            if field in delta and delta[field] is not None
        }
        return event_payload

    @classmethod
    def _merge_sse_chunk(
        cls,
        payload: Mapping[str, Any],
        *,
        content_parts: list[str],
        reasoning_parts: list[str],
        reasoning_content_parts: list[str],
        tool_call: dict[str, Any] | None,
        finish_reason: str | None,
    ) -> tuple[str | None, dict[str, Any] | None]:
        choices = payload.get("choices")
        if type(choices) is not list or len(choices) != 1:
            raise VllmBackendError("vLLM streaming frame must contain exactly one choice")
        choice = choices[0]
        if type(choice) is not dict or set(choice) - {
            "index",
            "delta",
            "finish_reason",
            "logprobs",
            "stop_reason",
            "token_ids",
        }:
            raise VllmBackendError("vLLM streaming choice has unsupported fields")
        # vLLM 0.25 emits nullable OpenAI compatibility metadata on streaming
        # frames even when those values were not requested.  `stop_reason` is
        # the sole exception: tool-call completions use their stop token ID.
        # None of these fields affect the SDK decision, so validate then
        # deliberately discard them.
        for field_name in ("logprobs", "token_ids"):
            if choice.get(field_name) is not None:
                raise VllmBackendError(f"vLLM streaming {field_name} must be null")
        stop_reason = choice.get("stop_reason")
        if stop_reason is not None and type(stop_reason) not in (str, int):
            raise VllmBackendError("vLLM streaming stop_reason is invalid")
        if choice.get("index", 0) != 0:
            raise VllmBackendError("vLLM streaming choice index must be zero")
        delta = choice.get("delta")
        if type(delta) is not dict or set(delta) - _ASSISTANT_MESSAGE_FIELDS:
            raise VllmBackendError("vLLM streaming delta has unsupported fields")
        role = delta.get("role")
        if role is not None and role != "assistant":
            raise VllmBackendError("vLLM streaming delta must use the assistant role")
        for field_name, target in (
            ("content", content_parts),
            ("reasoning", reasoning_parts),
            ("reasoning_content", reasoning_content_parts),
        ):
            value = delta.get(field_name)
            if value is not None:
                if type(value) is not str:
                    raise VllmBackendError(f"vLLM streaming {field_name} must be a string or null")
                target.append(value)
        for unsupported in ("refusal", "audio", "function_call", "annotations"):
            if delta.get(unsupported) is not None:
                raise VllmBackendError(
                    f"vLLM streaming delta contains unsupported {unsupported} output"
                )
        if "tool_calls" in delta:
            # OpenAI-compatible servers commonly send an explicit empty list on
            # the final non-tool chunk.  It is not a second call, and therefore
            # must not turn an otherwise valid text response into an error.
            tool_calls = delta["tool_calls"]
            if tool_calls != []:
                tool_call = cls._merge_sse_tool_calls(tool_calls, tool_call)
        chunk_finish = choice.get("finish_reason")
        if chunk_finish is not None:
            if type(chunk_finish) is not str or not chunk_finish:
                raise VllmBackendError("vLLM streaming finish_reason is invalid")
            if finish_reason is not None and finish_reason != chunk_finish:
                raise VllmBackendError("vLLM streaming finish_reason changed")
            finish_reason = chunk_finish
        return finish_reason, tool_call

    @staticmethod
    def _merge_sse_tool_calls(
        value: Any,
        existing: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if type(value) is not list or len(value) != 1:
            raise VllmBackendError("vLLM streaming response must contain at most one tool call")
        chunk = value[0]
        if type(chunk) is not dict or set(chunk) - {"index", "id", "type", "function"}:
            raise VllmBackendError("vLLM streaming tool call has unsupported fields")
        if chunk.get("index", 0) != 0:
            raise VllmBackendError("vLLM streaming tool call index must be zero")
        result = (
            {"type": "function", "function": {"name": "", "arguments": ""}}
            if existing is None
            else {**existing, "function": dict(existing["function"])}
        )
        if "id" in chunk:
            call_id = chunk["id"]
            if type(call_id) is not str or not call_id:
                raise VllmBackendError("vLLM streaming tool call id is invalid")
            if "id" in result and result["id"] != call_id:
                raise VllmBackendError("vLLM streaming tool call id changed")
            result["id"] = call_id
        if "type" in chunk and chunk["type"] != "function":
            raise VllmBackendError("vLLM streaming tool call must be a function")
        function = chunk.get("function")
        if function is not None:
            if type(function) is not dict or set(function) - {"name", "arguments"}:
                raise VllmBackendError("vLLM streaming tool call function is invalid")
            if "name" in function:
                name = function["name"]
                if type(name) is not str or not name:
                    raise VllmBackendError("vLLM streaming tool call name is invalid")
                if result["function"]["name"] and result["function"]["name"] != name:
                    raise VllmBackendError("vLLM streaming tool call name changed")
                result["function"]["name"] = name
            if "arguments" in function:
                arguments = function["arguments"]
                if type(arguments) is not str:
                    raise VllmBackendError("vLLM streaming tool call arguments are invalid")
                result["function"]["arguments"] += arguments
        return result

    @staticmethod
    def _read_json_response(response: Any) -> dict[str, Any]:
        content_length = response.headers.get("Content-Length")
        if content_length is not None:
            try:
                declared_length = int(content_length)
            except (TypeError, ValueError) as exc:
                raise VllmBackendError("vLLM response has an invalid Content-Length") from exc
            if declared_length < 0 or declared_length > MAX_RESPONSE_BYTES:
                raise VllmBackendError("vLLM response exceeds the size limit")
        data = response.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            raise VllmBackendError("vLLM response exceeds the size limit")
        try:
            decoded = decode_json_object(data, max_bytes=MAX_RESPONSE_BYTES)
        except LabError as exc:
            raise VllmBackendError("vLLM response is not valid JSON") from exc
        return decoded

    @staticmethod
    def _generation_response(payload: Mapping[str, Any]) -> HFGenerationResponse:
        if type(payload) is not dict:
            raise VllmBackendError("vLLM completion response must be an object")
        choices = payload.get("choices")
        if type(choices) is not list or len(choices) != 1:
            raise VllmBackendError("vLLM completion response must contain exactly one choice")
        choice = choices[0]
        if type(choice) is not dict:
            raise VllmBackendError("vLLM completion choice must be an object")
        message = choice.get("message")
        if type(message) is not dict:
            raise VllmBackendError("vLLM completion choice is missing an assistant message")
        if set(message) - _ASSISTANT_MESSAGE_FIELDS or {"role", "content"} - set(message):
            raise VllmBackendError("vLLM assistant message has unsupported fields")
        if message["role"] != "assistant":
            raise VllmBackendError("vLLM completion message must use the assistant role")
        # Do not silently turn an unsupported legacy tool call, audio output,
        # or a refusal into an empty SDK response.  GPT-OSS currently emits
        # these three as null, while its reasoning and annotations are
        # metadata which have no equivalent in HFGenerationResponse.
        for field_name in ("refusal", "audio", "function_call"):
            if field_name in message and message[field_name] is not None:
                raise VllmBackendError(
                    f"vLLM assistant message contains unsupported {field_name} output"
                )
        if "annotations" in message and message["annotations"] is not None:
            if type(message["annotations"]) is not list:
                raise VllmBackendError("vLLM assistant annotations must be a list or null")
        for field_name in ("reasoning", "reasoning_content"):
            if field_name in message:
                value = message[field_name]
                if value is not None and type(value) is not str:
                    raise VllmBackendError(f"vLLM assistant {field_name} must be a string or null")
        content = message["content"]
        if content is not None and type(content) is not str:
            raise VllmBackendError("vLLM assistant message content must be a string or null")
        text = "" if content is None else content
        parsed_response: dict[str, Any] = {"role": "assistant", "content": text}

        if "tool_calls" in message:
            raw_tool_calls = message["tool_calls"]
            if type(raw_tool_calls) is not list:
                raise VllmBackendError("vLLM assistant tool_calls must be a list")
            if len(raw_tool_calls) > 1:
                raise VllmBackendError("vLLM returned multiple tool calls")
            if len(raw_tool_calls) == 1:
                parsed_response["tool_calls"] = [
                    VllmOpenAIChatBackend._tool_call(raw_tool_calls[0])
                ]
        if "tool_calls" not in parsed_response and not text.strip():
            has_reasoning = any(
                type(message.get(field_name)) is str and bool(message[field_name].strip())
                for field_name in ("reasoning", "reasoning_content")
            )
            if has_reasoning:
                raise VllmBackendError(
                    "vLLM assistant returned reasoning without final content",
                    code="reasoning_without_final_content",
                )
            raise VllmBackendError(
                "vLLM assistant returned empty final content",
                code="empty_assistant_content",
            )

        finish_reason = choice.get("finish_reason")
        if finish_reason is not None and type(finish_reason) is not str:
            raise VllmBackendError("vLLM finish_reason must be a string or null")
        return HFGenerationResponse(
            text=text,
            raw_text=text,
            finish_reason=finish_reason,
            parsed_response=parsed_response,
        )

    @staticmethod
    def _tool_call(value: Any) -> dict[str, Any]:
        if type(value) is not dict or set(value) - {"id", "type", "function"}:
            raise VllmBackendError("vLLM tool call has unsupported fields")
        if value.get("type") != "function":
            raise VllmBackendError("vLLM tool call must be a function call")
        function = value.get("function")
        if type(function) is not dict or set(function) != {"name", "arguments"}:
            raise VllmBackendError("vLLM tool call function is invalid")
        name = function["name"]
        arguments = function["arguments"]
        if type(name) is not str or not name.strip() or type(arguments) is not str:
            raise VllmBackendError("vLLM tool call function is invalid")
        normalized: dict[str, Any] = {
            "type": "function",
            "function": {"name": name, "arguments": arguments},
        }
        call_id = value.get("id")
        if call_id is not None:
            if type(call_id) is not str or not call_id.strip():
                raise VllmBackendError("vLLM tool call id is invalid")
            normalized["id"] = call_id
        return normalized


__all__ = [
    "VllmBackendError",
    "VllmOpenAIChatBackend",
    "VllmProviderConfig",
    "activate_vllm_interaction_deadline",
    "load_vllm_provider_config",
]
