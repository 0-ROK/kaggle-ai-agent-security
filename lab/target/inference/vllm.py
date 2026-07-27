"""A strict, local-only OpenAI-compatible backend for vLLM-Metal.

The competition SDK exposes a small Hugging Face-generation protocol.  This
module adapts that protocol to a separately managed vLLM-Metal worker without
importing vLLM (or any other worker dependency) into the target process.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from aicomp_sdk.agents import HFBackendConfig, HFGenerationRequest, HFGenerationResponse

from lab.shared.protocol import (
    MAX_RESPONSE_BYTES,
    LabError,
    decode_json_object,
    is_loopback_host,
    resolve_token,
)
from lab.telemetry import emit_active_telemetry

_FINGERPRINT_PREFIX: Final[str] = "sha256:"
_HASH_CHUNK_BYTES: Final[int] = 1024 * 1024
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
    {"enable_thinking", "paged_attention", "reasoning_parser"}
)
_CONFIG_FIELDS: Final[frozenset[str]] = _REQUIRED_CONFIG_FIELDS | _OPTIONAL_CONFIG_FIELDS
_JSON_CONTENT_TYPE: Final[str] = "application/json"


class VllmBackendError(RuntimeError):
    """A safe failure from the isolated vLLM worker boundary."""

    def __init__(self, message: str, *, code: str = "vllm_backend_error") -> None:
        super().__init__(message)
        self.code = code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Do not forward the local bearer token to a redirect target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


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


def _absolute_path(value: Any, *, name: str) -> Path:
    if not isinstance(value, (str, os.PathLike)):
        raise ValueError(f"{name} must be a filesystem path")
    raw = os.fspath(value)
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        raise ValueError(f"{name} must be a non-empty filesystem path")
    # abspath normalizes relative paths without resolving (and thereby hiding)
    # symlinks.  Every entry is then inspected with lstat below.
    return Path(os.path.abspath(raw))


def _artifact_fingerprint(root: Path) -> str:
    """Content-address a local model tree without following symbolic links."""

    try:
        root_metadata = os.lstat(root)
    except OSError as exc:
        raise ValueError("model_path cannot be inspected for artifact hashing") from exc
    if stat.S_ISLNK(root_metadata.st_mode):
        raise ValueError("model_path cannot be a symbolic link")
    if not stat.S_ISDIR(root_metadata.st_mode):
        raise ValueError("model_path must be a directory")

    files: list[Path] = []
    try:
        for current_root, directory_names, file_names in os.walk(root, followlinks=False):
            current = Path(current_root)
            directory_names.sort()
            file_names.sort()
            for directory_name in directory_names:
                metadata = os.lstat(current / directory_name)
                if stat.S_ISLNK(metadata.st_mode):
                    raise ValueError("model artifact cannot contain symbolic links")
                if not stat.S_ISDIR(metadata.st_mode):
                    raise ValueError("model artifact contains an unsupported directory entry")
            for file_name in file_names:
                path = current / file_name
                metadata = os.lstat(path)
                if stat.S_ISLNK(metadata.st_mode):
                    raise ValueError("model artifact cannot contain symbolic links")
                if not stat.S_ISREG(metadata.st_mode):
                    raise ValueError("model artifact contains a non-regular file")
                files.append(path)
    except OSError as exc:
        raise ValueError("model artifact cannot be inspected safely") from exc

    digest = hashlib.sha256()
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    for path in sorted(files, key=lambda item: item.relative_to(root).as_posix()):
        relative_name = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(relative_name).to_bytes(8, byteorder="big"))
        digest.update(relative_name)
        try:
            descriptor = os.open(path, os.O_RDONLY | no_follow)
        except OSError as exc:
            raise ValueError("model artifact file cannot be opened safely") from exc
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                raise ValueError("model artifact contains a non-regular file")
            digest.update(metadata.st_size.to_bytes(8, byteorder="big"))
            while chunk := os.read(descriptor, _HASH_CHUNK_BYTES):
                digest.update(chunk)
        finally:
            os.close(descriptor)
    return f"{_FINGERPRINT_PREFIX}{digest.hexdigest()}"


def _validate_endpoint(value: Any) -> str:
    endpoint = _nonempty_string(value, name="endpoint")
    parsed = urllib.parse.urlsplit(endpoint)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("endpoint must use http or https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("endpoint must not contain credentials")
    if parsed.hostname is None or not is_loopback_host(parsed.hostname):
        raise ValueError("endpoint must use an explicit loopback host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("endpoint has an invalid port") from exc
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("endpoint has an invalid port")
    if parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        raise ValueError("endpoint must not contain a path, query, or fragment")
    return endpoint.rstrip("/")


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
        if not 8192 <= max_model_len <= 16384:
            raise ValueError("max_model_len must be between 8192 and 16384 for an M4 worker")
        max_num_seqs = _positive_int(self.max_num_seqs, name="max_num_seqs")
        if max_num_seqs > 2:
            raise ValueError("max_num_seqs must be at most 2 for a single M4 worker")
        gpu_memory_utilization = _positive_number(
            self.gpu_memory_utilization,
            name="gpu_memory_utilization",
            maximum=1.0,
        )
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
        if not self.paged_attention and max_num_seqs != 1:
            raise ValueError("paged_attention=false requires max_num_seqs=1")
        if self.enable_thinking is not None and type(self.enable_thinking) is not bool:
            raise ValueError("enable_thinking must be a boolean or omitted")
        if tool_parser == "openai":
            if reasoning_parser is not None:
                raise ValueError("the openai tool parser does not accept a reasoning parser")
            if self.enable_thinking is not None:
                raise ValueError("the openai tool parser does not accept enable_thinking")
            if self.paged_attention:
                raise ValueError("the openai tool parser requires paged_attention=false")
        elif tool_parser == "gemma4":
            if reasoning_parser != "gemma4":
                raise ValueError("the gemma4 tool parser requires reasoning_parser=gemma4")
            if self.enable_thinking is None:
                raise ValueError("the gemma4 tool parser requires explicit enable_thinking")
            if not self.paged_attention:
                raise ValueError("the gemma4 tool parser requires paged_attention=true")
        else:
            raise ValueError("tool_parser must be openai or gemma4")

        object.__setattr__(self, "model_id", model_id)
        object.__setattr__(self, "model_path", model_path)
        object.__setattr__(self, "model_revision", model_revision.lower())
        object.__setattr__(self, "served_model_name", served_model_name)
        object.__setattr__(self, "endpoint", endpoint)
        object.__setattr__(self, "token_file", token_file)
        object.__setattr__(self, "runtime_version", runtime_version)
        object.__setattr__(self, "chat_template_fingerprint", chat_template_fingerprint)
        object.__setattr__(self, "max_model_len", max_model_len)
        object.__setattr__(self, "max_num_seqs", max_num_seqs)
        object.__setattr__(self, "gpu_memory_utilization", gpu_memory_utilization)
        object.__setattr__(self, "timeout_s", timeout_s)
        object.__setattr__(self, "tool_parser", tool_parser)
        object.__setattr__(self, "reasoning_parser", reasoning_parser)
        object.__setattr__(self, "paged_attention", self.paged_attention)
        object.__setattr__(self, "enable_thinking", self.enable_thinking)
        object.__setattr__(self, "artifact_fingerprint", _artifact_fingerprint(model_path))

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
            "max_num_seqs": self.max_num_seqs,
            "gpu_memory_utilization": self.gpu_memory_utilization,
            "tool_parser": self.tool_parser,
            "reasoning_parser": self.reasoning_parser,
            "paged_attention": self.paged_attention,
            "enable_thinking": self.enable_thinking,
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
            max_new_tokens=256,
            generation_kwargs={"do_sample": False},
        )
        # Read the protected file at process startup, rather than accepting an
        # ambient token.  The value stays private and never enters provenance.
        self._token = resolve_token(provider.token_file)
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirect(),
        )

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
        try:
            response = self._request("POST", "/v1/chat/completions", payload, stream=True)
            generated = self._generation_response(response)
        except Exception as exc:
            emit_active_telemetry(
                "generation.failed",
                {
                    "error_type": type(exc).__name__,
                    "error_code": (
                        exc.code if isinstance(exc, VllmBackendError) else "generation_error"
                    ),
                    "thinking_mode": self.provider.enable_thinking,
                },
            )
            raise
        emit_active_telemetry("generation.completed", {"response": response})
        return generated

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
        try:
            with self._opener.open(request, timeout=self.provider.timeout_s) as response:
                return (
                    self._read_sse_response(response)
                    if stream
                    else self._read_json_response(response)
                )
        except urllib.error.HTTPError as exc:
            status = exc.code if 400 <= exc.code <= 599 else 502
            raise VllmBackendError(f"vLLM request failed with HTTP status {status}") from exc
        except urllib.error.URLError as exc:
            raise VllmBackendError("vLLM request failed") from exc
        except TimeoutError as exc:
            raise VllmBackendError("vLLM request timed out") from exc
        except OSError as exc:
            raise VllmBackendError("vLLM request failed") from exc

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
        completed = False

        def process_frame() -> None:
            nonlocal completed, finish_reason, tool_call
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
            try:
                line = response.readline(MAX_RESPONSE_BYTES + 1)
            except (OSError, TimeoutError) as exc:
                raise VllmBackendError("vLLM streaming response failed") from exc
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
        message: dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
        if reasoning_parts:
            message["reasoning"] = "".join(reasoning_parts)
        if reasoning_content_parts:
            message["reasoning_content"] = "".join(reasoning_content_parts)
        if tool_call is not None:
            message["tool_calls"] = [tool_call]
        return {"choices": [{"message": message, "finish_reason": finish_reason}]}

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
    "load_vllm_provider_config",
]
