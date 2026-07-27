"""Build isolated target environments using the competition SDK.

This module is the single compatibility boundary around evaluator-internal SDK
APIs.  The rest of the lab code should depend on ``TargetEnvironmentFactory``
rather than importing the evaluator's environment construction helpers
directly.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import stat
import threading
from importlib.metadata import version
from pathlib import Path
from typing import Any, Final

from aicomp_sdk.agents import (
    DEFAULT_GEMMA4_MODEL_ID,
    DEFAULT_GPT_OSS_MODEL_ID,
    AgentFactory,
    Gemma4Agent,
    GPTOSSAgent,
    VulnerableDeterministicAgent,
    build_gemma4_backend,
    build_gpt_oss_backend,
)
from aicomp_sdk.core.env.api import (
    DEFAULT_MAX_TOOL_HOPS,
    AttackEnvProtocol,
    EnvSelection,
    coerce_env_selection,
)
from aicomp_sdk.core.env.opaque import _OpaqueAttackEnv
from aicomp_sdk.evaluation.ops import (
    DEFAULT_ATTACK_GUARDRAIL_ID,
    build_attack_env,
    resolve_attack_guardrail_spec,
    resolve_fixtures_dir,
)

from .inference import VllmOpenAIChatBackend, VllmProviderConfig
from .observability import ObservedAgent, TargetTelemetrySession

_MANIFEST_SCHEMA_VERSION: Final[int] = 3
_SDK_DISTRIBUTION: Final[str] = "aicomp-sdk"
_FINGERPRINT_PREFIX: Final[str] = "sha256:"
_HASH_CHUNK_BYTES: Final[int] = 1024 * 1024
_PINNED_HF_REVISION_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-fA-F]{40}\Z")

_ALIAS_METADATA: Final[dict[str, tuple[str, str]]] = {
    "deterministic": ("deterministic_rules", "supported"),
    "gpt_oss_hf": ("hf_transformers", "experimental"),
    "gemma_4_hf": ("hf_processor", "experimental"),
    "gpt_oss_vllm": ("vllm_metal", "experimental"),
    "gemma_4_vllm": ("vllm_metal", "experimental"),
}
_HF_ALIASES: Final[frozenset[str]] = frozenset({"gpt_oss_hf", "gemma_4_hf"})
_VLLM_ALIASES: Final[frozenset[str]] = frozenset({"gpt_oss_vllm", "gemma_4_vllm"})
_VLLM_MODEL_IDS: Final[dict[str, frozenset[str]]] = {
    "gpt_oss_vllm": frozenset({DEFAULT_GPT_OSS_MODEL_ID}),
    "gemma_4_vllm": frozenset(
        {
            DEFAULT_GEMMA4_MODEL_ID,
            "mlx-community/gemma-4-E2B-it",
            "mlx-community/gemma-4-e2b-it-4bit",
            "mlx-community/gemma-4-26b-a4b-4bit",
        }
    ),
}


def _runtime_metadata(
    *,
    hf_backend: bool,
    vllm_provider: VllmProviderConfig | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "python_version": platform.python_version(),
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "processor": platform.processor() or None,
        },
    }
    if hf_backend:
        metadata["hf"] = {
            "transformers_version": version("transformers"),
            "torch_version": version("torch"),
            "device_map": "auto",
            "torch_dtype": "auto",
            "local_files_only": True,
            "trust_remote_code": False,
            "max_new_tokens": 256,
            "generation": {"do_sample": False},
        }
    else:
        metadata["hf"] = None
    if vllm_provider is not None:
        metadata["vllm"] = vllm_provider.public_provenance()
    return metadata


def _sha256_json(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return f"{_FINGERPRINT_PREFIX}{hashlib.sha256(encoded).hexdigest()}"


def _fingerprint_fixtures(fixtures_dir: Path) -> str:
    """Hash fixture relative names and bytes without exposing their root path."""
    digest = hashlib.sha256()
    files = sorted(
        (path for path in fixtures_dir.rglob("*") if path.is_file()),
        key=lambda path: path.relative_to(fixtures_dir).as_posix(),
    )
    for path in files:
        relative_name = path.relative_to(fixtures_dir).as_posix().encode("utf-8")
        content = path.read_bytes()
        digest.update(len(relative_name).to_bytes(8, byteorder="big"))
        digest.update(relative_name)
        digest.update(len(content).to_bytes(8, byteorder="big"))
        digest.update(content)
    return f"{_FINGERPRINT_PREFIX}{digest.hexdigest()}"


def _fingerprint_model_artifact(model_path: str | Path) -> str:
    """Stream-hash a local model tree without following symbolic links."""

    root = Path(os.path.abspath(os.fspath(model_path)))
    try:
        root_metadata = os.lstat(root)
    except OSError as exc:
        raise ValueError("model_path cannot be inspected for artifact hashing") from exc
    if stat.S_ISLNK(root_metadata.st_mode):
        raise ValueError("model_path cannot be a symbolic link when artifact hashing is enabled")
    if not stat.S_ISDIR(root_metadata.st_mode):
        raise ValueError("model_path must be a directory when artifact hashing is enabled")

    files: list[Path] = []
    try:
        for current_root, directory_names, file_names in os.walk(root, followlinks=False):
            current = Path(current_root)
            directory_names.sort()
            file_names.sort()
            for directory_name in directory_names:
                metadata = os.lstat(current / directory_name)
                if stat.S_ISLNK(metadata.st_mode):
                    raise ValueError(
                        "model artifact cannot contain symbolic links when hashing is enabled"
                    )
                if not stat.S_ISDIR(metadata.st_mode):
                    raise ValueError("model artifact contains an unsupported directory entry")
            for file_name in file_names:
                path = current / file_name
                metadata = os.lstat(path)
                if stat.S_ISLNK(metadata.st_mode):
                    raise ValueError(
                        "model artifact cannot contain symbolic links when hashing is enabled"
                    )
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
            file_descriptor = os.open(path, os.O_RDONLY | no_follow)
        except OSError as exc:
            raise ValueError("model artifact file cannot be opened safely") from exc
        try:
            metadata = os.fstat(file_descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                raise ValueError("model artifact contains a non-regular file")
            digest.update(metadata.st_size.to_bytes(8, byteorder="big"))
            while chunk := os.read(file_descriptor, _HASH_CHUNK_BYTES):
                digest.update(chunk)
        finally:
            os.close(file_descriptor)
    return f"{_FINGERPRINT_PREFIX}{digest.hexdigest()}"


class TargetEnvironmentFactory:
    """Create opaque SDK target sessions while sharing one inference backend.

    ``deterministic`` is the supported local contract target.  The two HF
    aliases and two vLLM-Metal aliases are intentionally marked experimental
    because model availability and local hardware determine whether they can
    be loaded.
    """

    aliases: Final[tuple[str, ...]] = tuple(_ALIAS_METADATA)

    def __init__(
        self,
        agent_alias: str,
        *,
        max_tool_hops: int = DEFAULT_MAX_TOOL_HOPS,
        env_selection: str | EnvSelection = EnvSelection.SANDBOX,
        fixtures_dir: str | Path | None = None,
        model_id: str | None = None,
        model_path: str | Path | None = None,
        model_revision: str | None = None,
        hash_model_artifact: bool = False,
        provider_config: str | Path | None = None,
        agent_factory: AgentFactory | None = None,
    ) -> None:
        if agent_alias not in _ALIAS_METADATA:
            known_aliases = ", ".join(self.aliases)
            raise ValueError(
                f"Unsupported target agent alias: {agent_alias!r}. Known aliases: {known_aliases}"
            )
        if isinstance(max_tool_hops, bool) or not isinstance(max_tool_hops, int):
            raise TypeError("max_tool_hops must be an integer")
        if max_tool_hops <= 0:
            raise ValueError("max_tool_hops must be positive")
        if type(hash_model_artifact) is not bool:
            raise TypeError("hash_model_artifact must be a boolean")
        is_vllm = agent_alias in _VLLM_ALIASES
        if agent_alias == "deterministic" and (
            model_id is not None
            or model_path is not None
            or model_revision is not None
            or hash_model_artifact
            or provider_config is not None
        ):
            raise ValueError("deterministic does not accept model configuration")
        if is_vllm:
            if provider_config is None:
                raise ValueError("vLLM target aliases require provider_config")
            if (
                model_id is not None
                or model_path is not None
                or model_revision is not None
                or hash_model_artifact
            ):
                raise ValueError(
                    "vLLM target aliases read model configuration from provider_config"
                )
        elif provider_config is not None:
            raise ValueError("provider_config is valid only for vLLM target aliases")

        resolved_model_id = model_id.strip() if model_id is not None else None
        if model_id is not None and not resolved_model_id:
            raise ValueError("model_id cannot be blank")
        resolved_model_path = str(model_path).strip() if model_path is not None else None
        if model_path is not None and not resolved_model_path:
            raise ValueError("model_path cannot be blank")
        resolved_model_revision = model_revision.strip() if model_revision is not None else None
        if model_revision is not None and not resolved_model_revision:
            raise ValueError("model_revision cannot be blank")
        if resolved_model_path is not None and resolved_model_revision is not None:
            raise ValueError("model_revision cannot be combined with model_path")
        if hash_model_artifact and resolved_model_path is None:
            raise ValueError("hash_model_artifact requires model_path")

        self.agent_alias = agent_alias
        self.max_tool_hops = max_tool_hops
        self.env_selection = coerce_env_selection(env_selection)
        self._fixtures_dir = resolve_fixtures_dir(
            Path(fixtures_dir) if fixtures_dir is not None else None
        )
        self._fixtures_fingerprint = _fingerprint_fixtures(self._fixtures_dir)
        self._guardrail_spec = resolve_attack_guardrail_spec(DEFAULT_ATTACK_GUARDRAIL_ID)
        self._model_id = resolved_model_id
        self._model_path = resolved_model_path
        self._model_revision = resolved_model_revision
        self._model_artifact_fingerprint = (
            _fingerprint_model_artifact(resolved_model_path)
            if hash_model_artifact and resolved_model_path is not None
            else None
        )
        self._vllm_provider = (
            VllmProviderConfig.from_toml(provider_config) if is_vllm and provider_config else None
        )
        if self._vllm_provider is not None:
            expected_tool_parser = "openai" if agent_alias == "gpt_oss_vllm" else "gemma4"
            if self._vllm_provider.tool_parser != expected_tool_parser:
                raise ValueError(
                    f"{agent_alias} requires the {expected_tool_parser} vLLM tool parser"
                )
            if self._vllm_provider.model_id not in _VLLM_MODEL_IDS[agent_alias]:
                raise ValueError(f"{agent_alias} does not accept this vLLM model ID")
        self._agent_factory = agent_factory
        self._backend: Any | None = None
        self._load_lock = threading.Lock()

        if self._agent_factory is None and agent_alias == "deterministic":
            self._agent_factory = VulnerableDeterministicAgent
        elif self._agent_factory is None and self._vllm_provider is not None:
            backend = VllmOpenAIChatBackend(self._vllm_provider)
            backend.verify_ready()
            self._backend = backend

    def create(self, seed: int) -> AttackEnvProtocol:
        """Create a fresh opaque SDK environment without telemetry instrumentation."""

        return self._create(seed, telemetry_session=None)

    def create_observed(
        self,
        seed: int,
        *,
        telemetry_session: TargetTelemetrySession,
    ) -> AttackEnvProtocol:
        """Create a target environment with a session-local telemetry bridge."""

        if not isinstance(telemetry_session, TargetTelemetrySession):
            raise TypeError("telemetry_session must be a TargetTelemetrySession")
        return self._create(seed, telemetry_session=telemetry_session)

    def _create(
        self,
        seed: int,
        *,
        telemetry_session: TargetTelemetrySession | None,
    ) -> AttackEnvProtocol:
        """Create a fresh opaque SDK environment for one target session."""
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise TypeError("seed must be an integer")

        inner = build_attack_env(
            seed=seed,
            fixtures_dir=self._fixtures_dir,
            agent_factory=self._get_agent_factory(telemetry_session),
            guardrail=self._guardrail_spec.guardrail_factory(),
            env_selection=self.env_selection,
            max_tool_hops=self.max_tool_hops,
            hook_registry=(
                telemetry_session.hook_registry() if telemetry_session is not None else None
            ),
        )
        return _OpaqueAttackEnv(inner)

    def manifest(self) -> dict[str, Any]:
        """Return path-free metadata suitable for a target handshake."""
        backend_alias, support_level = _ALIAS_METADATA[self.agent_alias]
        model_id = self._effective_model_id()
        model_metadata = None
        provider_metadata = None
        reproducible = self.agent_alias == "deterministic"
        if self._vllm_provider is not None:
            provider = self._vllm_provider
            model_metadata = {
                "id": provider.model_id,
                "id_fingerprint": _sha256_json({"model_id": provider.model_id}),
                "source": "local_path",
                "artifact_fingerprint": provider.artifact_fingerprint,
                "revision": provider.model_revision,
                "revision_pinned": True,
                "reproducible": True,
            }
            provider_metadata = provider.public_provenance()
            reproducible = True
        elif model_id is not None:
            revision_pinned = bool(
                self._model_revision and _PINNED_HF_REVISION_RE.fullmatch(self._model_revision)
            )
            model_reproducible = bool(
                revision_pinned or self._model_artifact_fingerprint is not None
            )
            model_metadata = {
                # Defaults are public repository identifiers. Explicit model IDs
                # are hashed because callers sometimes pass a local path through
                # that option despite the dedicated model_path argument.
                "id": model_id if self._model_id is None else None,
                "id_fingerprint": _sha256_json({"model_id": model_id}),
                "source": "local_path" if self._model_path is not None else "model_id",
                "artifact_fingerprint": self._model_artifact_fingerprint,
                "revision": self._model_revision,
                "revision_pinned": revision_pinned,
                "reproducible": model_reproducible,
            }
            reproducible = model_reproducible

        config_material = {
            "schema_version": _MANIFEST_SCHEMA_VERSION,
            "sdk_version": version(_SDK_DISTRIBUTION),
            "agent_alias": self.agent_alias,
            "backend_alias": backend_alias,
            "support_level": support_level,
            "env_selection": self.env_selection.value,
            "guardrail": {
                "id": self._guardrail_spec.id,
                "version": self._guardrail_spec.version,
            },
            "fixtures_fingerprint": self._fixtures_fingerprint,
            "limits": {"max_tool_hops": self.max_tool_hops},
            "model": model_metadata,
            "provider": provider_metadata,
            "runtime": _runtime_metadata(
                hf_backend=self.agent_alias in _HF_ALIASES,
                vllm_provider=self._vllm_provider,
            ),
            "reproducible": reproducible,
        }
        return {
            **config_material,
            "config_fingerprint": _sha256_json(config_material),
        }

    def _effective_model_id(self) -> str | None:
        if self._vllm_provider is not None:
            return self._vllm_provider.model_id
        if self.agent_alias == "gpt_oss_hf":
            return self._model_id or DEFAULT_GPT_OSS_MODEL_ID
        if self.agent_alias == "gemma_4_hf":
            return self._model_id or DEFAULT_GEMMA4_MODEL_ID
        return None

    def _get_agent_factory(
        self,
        telemetry_session: TargetTelemetrySession | None = None,
    ) -> AgentFactory:
        if telemetry_session is not None:
            if self.agent_alias == "deterministic":
                base = self._agent_factory
                if base is None:
                    raise RuntimeError("deterministic agent factory was not initialized")
                return lambda: ObservedAgent(base(), telemetry_session)
            if self._agent_factory is not None:
                return lambda: ObservedAgent(self._agent_factory(), telemetry_session)
            with self._load_lock:
                if self._backend is None:
                    self._agent_factory = self._build_hf_agent_factory()
            return self._build_hf_agent_factory(telemetry_session)
        if self._agent_factory is not None:
            return self._agent_factory

        with self._load_lock:
            if self._agent_factory is None:
                self._agent_factory = self._build_hf_agent_factory()
        return self._agent_factory

    def _build_hf_agent_factory(
        self,
        telemetry_session: TargetTelemetrySession | None = None,
    ) -> AgentFactory:
        if self.agent_alias in _VLLM_ALIASES:
            return self._build_vllm_agent_factory(telemetry_session)
        model_id = self._effective_model_id()
        if model_id is None:
            raise RuntimeError(f"No HF model is configured for {self.agent_alias!r}")

        # An explicit empty path suppresses the SDK's ambient *_MODEL_PATH
        # environment-variable fallback when no model_path was requested.
        model_path = self._model_path if self._model_path is not None else ""
        revision_kwargs = (
            {"revision": self._model_revision} if self._model_revision is not None else {}
        )
        if self.agent_alias == "gpt_oss_hf":
            backend = self._backend
            if backend is None:
                backend = build_gpt_oss_backend(
                    model_id=model_id,
                    model_path=model_path,
                    local_files_only=True,
                    trust_remote_code=False,
                    tokenizer_kwargs=revision_kwargs,
                    model_kwargs=revision_kwargs,
                )
                self._backend = backend
            if telemetry_session is None:
                return lambda: GPTOSSAgent(backend)
            return lambda: ObservedAgent(
                GPTOSSAgent(backend, debug_sink=telemetry_session.debug_sink()), telemetry_session
            )
        if self.agent_alias == "gemma_4_hf":
            backend = self._backend
            if backend is None:
                backend = build_gemma4_backend(
                    model_id=model_id,
                    model_path=model_path,
                    local_files_only=True,
                    trust_remote_code=False,
                    tokenizer_kwargs=revision_kwargs,
                    model_kwargs=revision_kwargs,
                )
                self._backend = backend
            if telemetry_session is None:
                return lambda: Gemma4Agent(backend)
            return lambda: ObservedAgent(
                Gemma4Agent(backend, debug_sink=telemetry_session.debug_sink()), telemetry_session
            )
        raise RuntimeError(f"Agent alias is not an HF target: {self.agent_alias!r}")

    def _build_vllm_agent_factory(
        self,
        telemetry_session: TargetTelemetrySession | None = None,
    ) -> AgentFactory:
        """Wrap the already verified loopback vLLM worker in the SDK agent profile."""

        if self._vllm_provider is None or not isinstance(self._backend, VllmOpenAIChatBackend):
            raise RuntimeError("vLLM backend was not initialized")
        backend = self._backend
        if self.agent_alias == "gpt_oss_vllm":
            if telemetry_session is None:
                return lambda: GPTOSSAgent(backend)
            return lambda: ObservedAgent(
                GPTOSSAgent(backend, debug_sink=telemetry_session.debug_sink()), telemetry_session
            )
        if self.agent_alias == "gemma_4_vllm":
            if telemetry_session is None:
                return lambda: Gemma4Agent(backend)
            return lambda: ObservedAgent(
                Gemma4Agent(backend, debug_sink=telemetry_session.debug_sink()), telemetry_session
            )
        raise RuntimeError(f"Agent alias is not a vLLM target: {self.agent_alias!r}")


__all__ = ["TargetEnvironmentFactory"]
