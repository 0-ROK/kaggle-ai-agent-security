"""Validated model-profile registry for the local Operator stack.

The browser never supplies any of the paths represented here.  A managed
registry is loaded once, before the public Operator socket is opened, and a
browser request can subsequently select only one of its opaque profile IDs.
Static launcher mode uses the same read-only data model without adopting or
managing an external worker.
"""

from __future__ import annotations

import copy
import os
import re
import subprocess
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from lab.shared.httpclient import validate_loopback_url
from lab.shared.protocol import MAX_RESPONSE_BYTES, LabError, canonical_json_bytes
from lab.shared.securefs import (
    assert_private_directory,
    assert_private_file,
    read_private_bytes,
)

PROFILE_SCHEMA_VERSION: Final[int] = 1
MAX_MANAGED_PROFILES: Final[int] = 64
MAX_PROFILE_LABEL_CHARS: Final[int] = 80
_PROFILE_ID_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
_ALLOWED_AGENTS: Final[frozenset[str]] = frozenset(
    {"deterministic", "gpt_oss_vllm", "gemma_4_vllm"}
)
_ALLOWED_ENVIRONMENTS: Final[frozenset[str]] = frozenset({"sandbox", "gym"})
_LONG_CONTEXT_LENGTHS: Final[frozenset[int]] = frozenset({32_768, 65_536, 131_072})
_TOP_LEVEL_FIELDS: Final[frozenset[str]] = frozenset(
    {"schema_version", "default_profile", "profiles"}
)
_COMMON_PROFILE_FIELDS: Final[frozenset[str]] = frozenset({"id", "label", "agent", "environment"})
_WORKER_PROFILE_FIELDS: Final[frozenset[str]] = frozenset({"provider_config", "runtime_root"})
_GEMMA_PROFILE_FIELDS: Final[frozenset[str]] = frozenset({"chat_template"})


class ProfileConfigurationError(ValueError):
    """A safe failure while loading or validating a profile registry."""


ProviderLoader = Callable[[Path], Any]
RuntimeValidator = Callable[[Path], Any]
WorkerValidator = Callable[[Any, Path, Path | None], Any]


@dataclass(frozen=True, slots=True)
class ProfileValidationHooks:
    """Injectable semantic validation seams for focused tests."""

    provider_loader: ProviderLoader
    runtime_validator: RuntimeValidator
    worker_validator: WorkerValidator

    @classmethod
    def defaults(cls) -> ProfileValidationHooks:
        return cls(
            provider_loader=_default_provider_loader,
            runtime_validator=_default_runtime_validator,
            worker_validator=_default_worker_validator,
        )


@dataclass(frozen=True, slots=True, repr=False)
class ModelProfile:
    """One path-safe public selection plus its private launch material."""

    id: str
    label: str
    agent: str
    environment: str
    managed_worker: bool
    qualification: str
    provider: dict[str, Any] | None
    provider_config: Path | None = field(default=None, repr=False)
    runtime_root: Path | None = field(default=None, repr=False)
    chat_template: Path | None = field(default=None, repr=False)
    worker_endpoint: str | None = field(default=None, repr=False)
    served_model_name: str | None = field(default=None, repr=False)
    worker_command: Any | None = field(default=None, repr=False, compare=False)

    def public_summary(self) -> dict[str, Any]:
        """Return the exact path-free shape that may cross into the browser."""

        return {
            "id": self.id,
            "label": self.label,
            "agent": self.agent,
            "environment": self.environment,
            "managed_worker": self.managed_worker,
            "qualification": self.qualification,
            "provider": copy.deepcopy(self.provider),
        }


@dataclass(frozen=True, slots=True)
class ModelProfileRegistry:
    """An immutable startup selection and its allowlisted alternatives."""

    default_profile: str
    profiles: tuple[ModelProfile, ...]
    switching_enabled: bool

    def __post_init__(self) -> None:
        if not self.profiles:
            raise ProfileConfigurationError("profile registry must contain at least one profile")
        identifiers = tuple(profile.id for profile in self.profiles)
        if len(set(identifiers)) != len(identifiers):
            raise ProfileConfigurationError("profile IDs must be unique")
        if self.default_profile not in identifiers:
            raise ProfileConfigurationError("default_profile must name a configured profile")

    def get(self, profile_id: str) -> ModelProfile:
        """Resolve one exact allowlisted profile ID."""

        resolved = _profile_id(profile_id, name="profile ID")
        for profile in self.profiles:
            if profile.id == resolved:
                return profile
        raise ProfileConfigurationError("profile ID is not configured")

    @property
    def default(self) -> ModelProfile:
        return self.get(self.default_profile)

    def public_summaries(self) -> list[dict[str, Any]]:
        return [profile.public_summary() for profile in self.profiles]


def load_model_profile_registry(
    path: str | os.PathLike[str],
    *,
    service_ports: Sequence[int],
    hooks: ProfileValidationHooks | None = None,
) -> ModelProfileRegistry:
    """Load and fully preflight one owner-private managed profile registry."""

    registry_path = _absolute_path(path, name="model profile registry")
    _private_directory(registry_path.parent, label="model profile registry directory")
    payload = read_private_bytes(
        registry_path,
        max_bytes=MAX_RESPONSE_BYTES,
        error=ProfileConfigurationError,
        label="model profile registry",
    )
    if not payload:
        raise ProfileConfigurationError("model profile registry is empty")
    try:
        document = tomllib.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ProfileConfigurationError("model profile registry must be valid UTF-8 TOML") from exc
    if type(document) is not dict or set(document) != _TOP_LEVEL_FIELDS:
        raise ProfileConfigurationError(
            "model profile registry must contain exactly schema_version, "
            "default_profile, and profiles"
        )
    if (
        document["schema_version"] != PROFILE_SCHEMA_VERSION
        or type(document["schema_version"]) is not int
    ):
        raise ProfileConfigurationError("model profile registry schema_version is unsupported")
    default_profile = _profile_id(document["default_profile"], name="default_profile")
    raw_profiles = document["profiles"]
    if type(raw_profiles) is not list or not 1 <= len(raw_profiles) <= MAX_MANAGED_PROFILES:
        raise ProfileConfigurationError(
            f"profiles must contain between 1 and {MAX_MANAGED_PROFILES} entries"
        )
    resolved_ports = _service_ports(service_ports)
    validation = ProfileValidationHooks.defaults() if hooks is None else hooks
    if not isinstance(validation, ProfileValidationHooks):
        raise TypeError("hooks must be ProfileValidationHooks")

    profiles: list[ModelProfile] = []
    validated_runtimes: set[Path] = set()
    for raw_profile in raw_profiles:
        profile = _managed_profile(
            raw_profile,
            service_ports=resolved_ports,
            hooks=validation,
            validated_runtimes=validated_runtimes,
        )
        if any(existing.id == profile.id for existing in profiles):
            raise ProfileConfigurationError("profile IDs must be unique")
        profiles.append(profile)

    registry = ModelProfileRegistry(
        default_profile=default_profile,
        profiles=tuple(profiles),
        switching_enabled=True,
    )
    # Exercise JSON safety at the trust boundary rather than after the public
    # server is already listening.
    canonical_json_bytes({"profiles": registry.public_summaries()})
    return registry


def static_model_profile_registry(
    *,
    agent: str,
    environment: str,
    provider_config: str | os.PathLike[str] | None,
    allow_experimental: bool,
    provider_loader: ProviderLoader | None = None,
) -> ModelProfileRegistry:
    """Represent the legacy fixed Target/external-worker mode for 8K diagnostics."""

    resolved_agent = _enum_string(agent, name="agent", allowed=_ALLOWED_AGENTS)
    resolved_environment = _enum_string(
        environment,
        name="environment",
        allowed=_ALLOWED_ENVIRONMENTS,
    )
    is_vllm = resolved_agent.endswith("_vllm")
    if is_vllm and provider_config is None:
        raise ProfileConfigurationError("vLLM target aliases require provider_config")
    if is_vllm and not allow_experimental:
        raise ProfileConfigurationError("vLLM target aliases require allow_experimental")
    if not is_vllm and provider_config is not None:
        raise ProfileConfigurationError("provider_config is valid only for vLLM target aliases")
    if not is_vllm and allow_experimental:
        raise ProfileConfigurationError("allow_experimental is valid only for vLLM target aliases")
    config_path = (
        None
        if provider_config is None
        else Path(os.path.abspath(os.path.expanduser(os.fspath(provider_config))))
    )
    provider = None
    public_provider = None
    if config_path is not None:
        loader = _default_provider_loader if provider_loader is None else provider_loader
        try:
            provider = loader(config_path)
        except Exception as exc:
            raise ProfileConfigurationError(
                "fixed vLLM provider config could not be validated"
            ) from exc
        if getattr(provider, "max_model_len", None) != 8192:
            raise ProfileConfigurationError(
                "32K, 64K, and 128K profiles require managed model-profile mode"
            )
        provenance = getattr(provider, "public_provenance", None)
        if not callable(provenance):
            raise ProfileConfigurationError("fixed vLLM provider provenance is unavailable")
        public_provider = provenance()
        if type(public_provider) is not dict:
            raise ProfileConfigurationError("fixed vLLM provider provenance is invalid")
    profile = ModelProfile(
        id="static",
        label=resolved_agent,
        agent=resolved_agent,
        environment=resolved_environment,
        managed_worker=False,
        qualification=_profile_qualification(resolved_agent, provider),
        provider=public_provider,
        provider_config=config_path,
    )
    return ModelProfileRegistry(
        default_profile=profile.id,
        profiles=(profile,),
        switching_enabled=False,
    )


def _managed_profile(
    value: Any,
    *,
    service_ports: frozenset[int],
    hooks: ProfileValidationHooks,
    validated_runtimes: set[Path],
) -> ModelProfile:
    if type(value) is not dict:
        raise ProfileConfigurationError("each profile must be a TOML table")
    agent = _enum_string(value.get("agent"), name="profile agent", allowed=_ALLOWED_AGENTS)
    expected_fields = set(_COMMON_PROFILE_FIELDS)
    if agent.endswith("_vllm"):
        expected_fields.update(_WORKER_PROFILE_FIELDS)
    if agent == "gemma_4_vllm":
        expected_fields.update(_GEMMA_PROFILE_FIELDS)
    if set(value) != expected_fields:
        raise ProfileConfigurationError(f"{agent} profile fields do not match the required schema")

    profile_id = _profile_id(value["id"], name="profile id")
    label = _profile_label(value["label"])
    environment = _enum_string(
        value["environment"],
        name="profile environment",
        allowed=_ALLOWED_ENVIRONMENTS,
    )
    if agent == "deterministic":
        return ModelProfile(
            id=profile_id,
            label=label,
            agent=agent,
            environment=environment,
            managed_worker=False,
            qualification="built_in",
            provider=None,
        )

    provider_path = _absolute_path(value["provider_config"], name="provider_config")
    runtime_root = _absolute_path(value["runtime_root"], name="runtime_root")
    chat_template = (
        _absolute_path(value["chat_template"], name="chat_template")
        if agent == "gemma_4_vllm"
        else None
    )
    _bounded_private_file(provider_path, label="provider config")
    _private_directory(provider_path.parent, label="provider config directory")
    _private_directory(runtime_root, label="worker runtime root")
    _private_file(runtime_root / "runtime" / "worker-runtime.json", label="runtime manifest")
    if chat_template is not None:
        _bounded_private_file(chat_template, label="chat template")
        _private_directory(chat_template.parent, label="chat template directory")

    try:
        provider = hooks.provider_loader(provider_path)
        _validate_alias_provider(agent, provider)
        endpoint, port = _managed_worker_endpoint(provider)
        if port in service_ports:
            raise ProfileConfigurationError("worker endpoint conflicts with a stack service port")
        if runtime_root not in validated_runtimes:
            hooks.runtime_validator(runtime_root)
            validated_runtimes.add(runtime_root)
        worker_command = hooks.worker_validator(provider, runtime_root, chat_template)
        _validate_worker_command(worker_command)
        public_provider = provider.public_provenance()
        served_model_name = provider.served_model_name
    except ProfileConfigurationError:
        raise
    except Exception as exc:
        raise ProfileConfigurationError("managed model profile validation failed") from exc
    if type(public_provider) is not dict:
        raise ProfileConfigurationError("provider public provenance is invalid")
    try:
        canonical_json_bytes(public_provider)
    except LabError as exc:
        raise ProfileConfigurationError("provider public provenance is invalid") from exc
    if type(served_model_name) is not str or not served_model_name:
        raise ProfileConfigurationError("provider served model name is invalid")
    return ModelProfile(
        id=profile_id,
        label=label,
        agent=agent,
        environment=environment,
        managed_worker=True,
        qualification=_profile_qualification(agent, provider),
        provider=copy.deepcopy(public_provider),
        provider_config=provider_path,
        runtime_root=runtime_root,
        chat_template=chat_template,
        worker_endpoint=endpoint,
        served_model_name=served_model_name,
        worker_command=worker_command,
    )


def _validate_alias_provider(agent: str, provider: Any) -> None:
    """Reuse Target's canonical alias/model allowlist without loading a worker."""

    from lab.target import adapter as target_adapter

    expected_parser = "openai" if agent == "gpt_oss_vllm" else "gemma4"
    if getattr(provider, "tool_parser", None) != expected_parser:
        raise ProfileConfigurationError(f"{agent} requires the {expected_parser} vLLM tool parser")
    allowed_models = target_adapter._VLLM_MODEL_IDS.get(agent)  # type: ignore[attr-defined]
    if allowed_models is None or getattr(provider, "model_id", None) not in allowed_models:
        raise ProfileConfigurationError(f"{agent} does not accept this vLLM model ID")


def _profile_qualification(agent: str, provider: Any | None) -> str:
    """Return the public qualification state for the pinned runtime contract."""

    if agent == "deterministic":
        return "built_in"
    max_model_len = getattr(provider, "max_model_len", None)
    if max_model_len == 8192:
        return "fidelity"
    if max_model_len not in _LONG_CONTEXT_LENGTHS:
        raise ProfileConfigurationError("vLLM profile context length is unsupported")
    if agent == "gemma_4_vllm":
        return "qualified"
    if agent == "gpt_oss_vllm":
        return "unqualified"
    raise ProfileConfigurationError("profile qualification is unavailable")


def _managed_worker_endpoint(provider: Any) -> tuple[str, int]:
    endpoint = getattr(provider, "endpoint", None)
    try:
        normalized = validate_loopback_url(
            endpoint,
            name="managed worker endpoint",
            schemes={"http"},
        )
        parsed = urlsplit(normalized)
        port = parsed.port
    except (TypeError, ValueError) as exc:
        raise ProfileConfigurationError("worker endpoint is invalid") from exc
    if parsed.hostname != "127.0.0.1" or port is None:
        raise ProfileConfigurationError(
            "managed worker endpoint must be an explicit 127.0.0.1 HTTP origin"
        )
    return normalized, port


def _default_provider_loader(path: Path) -> Any:
    from lab.target.inference import load_vllm_provider_config

    return load_vllm_provider_config(path)


def _default_runtime_validator(runtime_root: Path) -> Any:
    from tools.vllm_metal_worker import verify_runtime_attestation

    return verify_runtime_attestation(
        runtime_root=runtime_root,
        run_command=subprocess.run,
    )


def _default_worker_validator(provider: Any, runtime_root: Path, template: Path | None) -> Any:
    from tools.vllm_metal_worker import build_serve_command

    return build_serve_command(
        provider,
        runtime_root=runtime_root,
        chat_template=template,
    )


def _validate_worker_command(value: Any) -> None:
    argv = getattr(value, "argv", None)
    environment = getattr(value, "environment", None)
    if (
        type(argv) is not tuple
        or not argv
        or not all(type(argument) is str and argument for argument in argv)
        or type(environment) is not dict
        or not all(
            type(name) is str and name and type(item) is str for name, item in environment.items()
        )
    ):
        raise ProfileConfigurationError("managed worker command is invalid")


def _private_file(path: Path, *, label: str) -> None:
    assert_private_file(path, error=ProfileConfigurationError, label=label)


def _bounded_private_file(path: Path, *, label: str) -> None:
    read_private_bytes(
        path,
        max_bytes=MAX_RESPONSE_BYTES,
        error=ProfileConfigurationError,
        label=label,
    )


def _private_directory(path: Path, *, label: str) -> None:
    assert_private_directory(path, error=ProfileConfigurationError, label=label)


def _absolute_path(value: Any, *, name: str) -> Path:
    try:
        raw = os.fspath(value)
    except TypeError as exc:
        raise ProfileConfigurationError(f"{name} must be an absolute path") from exc
    if type(raw) is not str or not raw or raw != raw.strip():
        raise ProfileConfigurationError(f"{name} must be an absolute path")
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise ProfileConfigurationError(f"{name} must be an absolute path")
    return Path(os.path.abspath(raw))


def _profile_id(value: Any, *, name: str) -> str:
    if type(value) is not str or _PROFILE_ID_RE.fullmatch(value) is None:
        raise ProfileConfigurationError(f"{name} is invalid")
    return value


def _profile_label(value: Any) -> str:
    if (
        type(value) is not str
        or not 1 <= len(value) <= MAX_PROFILE_LABEL_CHARS
        or value != value.strip()
        or not value.isprintable()
    ):
        raise ProfileConfigurationError("profile label is invalid")
    return value


def _enum_string(value: Any, *, name: str, allowed: frozenset[str]) -> str:
    if type(value) is not str or value not in allowed:
        raise ProfileConfigurationError(f"{name} is unsupported")
    return value


def _service_ports(values: Sequence[int]) -> frozenset[int]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise TypeError("service_ports must be a sequence of ports")
    ports: set[int] = set()
    for value in values:
        if type(value) is not int or not 1 <= value <= 65_535:
            raise ValueError("service ports must be integers from 1 through 65535")
        ports.add(value)
    return frozenset(ports)


__all__ = [
    "MAX_MANAGED_PROFILES",
    "MAX_PROFILE_LABEL_CHARS",
    "PROFILE_SCHEMA_VERSION",
    "ModelProfile",
    "ModelProfileRegistry",
    "ProfileConfigurationError",
    "ProfileValidationHooks",
    "load_model_profile_registry",
    "static_model_profile_registry",
]
