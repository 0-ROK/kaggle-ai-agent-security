"""Security and schema contracts for the managed model-profile registry."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from lab.operator_stack_profiles import (
    ModelProfileRegistry,
    ProfileConfigurationError,
    ProfileValidationHooks,
    load_model_profile_registry,
    static_model_profile_registry,
)


@dataclass(frozen=True)
class _Provider:
    model_id: str = "openai/gpt-oss-20b"
    tool_parser: str = "openai"
    endpoint: str = "http://127.0.0.1:8000"
    served_model_name: str = "served-model"
    max_model_len: int = 8192

    def public_provenance(self) -> dict[str, Any]:
        return {
            "provider": "vllm_metal",
            "model_id": self.model_id,
            "served_model_name": self.served_model_name,
        }


@dataclass(frozen=True)
class _WorkerCommand:
    argv: tuple[str, ...] = ("worker", "serve")
    environment: dict[str, str] | None = None

    def __post_init__(self) -> None:
        if self.environment is None:
            object.__setattr__(self, "environment", {})


def _private_file(path: Path, payload: str = "fixture") -> Path:
    path.write_text(payload, encoding="utf-8")
    path.chmod(0o600)
    return path


def _runtime(tmp_path: Path) -> Path:
    root = tmp_path / "runtime-root"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    manifest_dir = root / "runtime"
    manifest_dir.mkdir()
    _private_file(manifest_dir / "worker-runtime.json", "{}")
    return root


def _registry(tmp_path: Path, document: str) -> Path:
    tmp_path.chmod(0o700)
    return _private_file(tmp_path / "profiles.toml", document)


def _hooks(
    providers: dict[Path, _Provider],
    *,
    runtime_calls: list[Path] | None = None,
    worker_calls: list[tuple[_Provider, Path, Path | None]] | None = None,
) -> ProfileValidationHooks:
    def load(path: Path) -> _Provider:
        return providers[path]

    def validate_runtime(path: Path) -> None:
        if runtime_calls is not None:
            runtime_calls.append(path)

    def validate_worker(
        provider: _Provider,
        root: Path,
        template: Path | None,
    ) -> _WorkerCommand:
        if worker_calls is not None:
            worker_calls.append((provider, root, template))
        return _WorkerCommand()

    return ProfileValidationHooks(
        provider_loader=load,
        runtime_validator=validate_runtime,
        worker_validator=validate_worker,
    )


def test_deterministic_registry_is_strict_path_safe_and_accepts_pathlike(
    tmp_path: Path,
) -> None:
    path = _registry(
        tmp_path,
        """
schema_version = 1
default_profile = "deterministic"

[[profiles]]
id = "deterministic"
label = "Deterministic"
agent = "deterministic"
environment = "sandbox"
""".strip(),
    )

    registry = load_model_profile_registry(path, service_ports=(8765, 8766, 8767))

    assert isinstance(registry, ModelProfileRegistry)
    assert registry.switching_enabled is True
    assert registry.default.id == "deterministic"
    assert registry.public_summaries() == [
        {
            "id": "deterministic",
            "label": "Deterministic",
            "agent": "deterministic",
            "environment": "sandbox",
            "managed_worker": False,
            "qualification": "built_in",
            "provider": None,
        }
    ]


def test_managed_profiles_validate_semantics_once_and_may_share_worker_endpoint(
    tmp_path: Path,
) -> None:
    runtime = _runtime(tmp_path)
    first_config = _private_file(tmp_path / "first.toml")
    second_config = _private_file(tmp_path / "second.toml")
    runtime_calls: list[Path] = []
    worker_calls: list[tuple[_Provider, Path, Path | None]] = []
    provider = _Provider()
    path = _registry(
        tmp_path,
        f"""
schema_version = 1
default_profile = "first"

[[profiles]]
id = "first"
label = "First"
agent = "gpt_oss_vllm"
environment = "sandbox"
provider_config = "{first_config}"
runtime_root = "{runtime}"

[[profiles]]
id = "second"
label = "Second"
agent = "gpt_oss_vllm"
environment = "gym"
provider_config = "{second_config}"
runtime_root = "{runtime}"
""".strip(),
    )

    registry = load_model_profile_registry(
        path,
        service_ports=(8765, 8766, 8767),
        hooks=_hooks(
            {first_config: provider, second_config: provider},
            runtime_calls=runtime_calls,
            worker_calls=worker_calls,
        ),
    )

    assert [profile.id for profile in registry.profiles] == ["first", "second"]
    assert runtime_calls == [runtime]
    assert worker_calls == [
        (provider, runtime, None),
        (provider, runtime, None),
    ]
    assert all(profile.worker_endpoint == "http://127.0.0.1:8000" for profile in registry.profiles)
    assert all(profile.qualification == "fidelity" for profile in registry.profiles)
    assert registry.default.worker_command == _WorkerCommand()
    assert str(first_config) not in repr(registry.profiles[0])
    assert str(runtime) not in str(registry.public_summaries())


def test_gemma_profile_requires_and_validates_a_private_template(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    config = _private_file(tmp_path / "gemma.toml")
    template = _private_file(tmp_path / "gemma4.jinja", "{{ messages }}")
    provider = _Provider(
        model_id="mlx-community/gemma-4-E2B-it",
        tool_parser="gemma4",
    )
    calls: list[tuple[_Provider, Path, Path | None]] = []
    path = _registry(
        tmp_path,
        f"""
schema_version = 1
default_profile = "gemma"

[[profiles]]
id = "gemma"
label = "Gemma"
agent = "gemma_4_vllm"
environment = "sandbox"
provider_config = "{config}"
runtime_root = "{runtime}"
chat_template = "{template}"
""".strip(),
    )

    registry = load_model_profile_registry(
        path,
        service_ports=(),
        hooks=_hooks({config: provider}, worker_calls=calls),
    )

    assert registry.default.chat_template == template
    assert calls == [(provider, runtime, template)]


def test_long_context_qualification_is_model_specific(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    gpt_config = _private_file(tmp_path / "gpt.toml")
    gemma_config = _private_file(tmp_path / "gemma.toml")
    template = _private_file(tmp_path / "gemma4.jinja", "{{ messages }}")
    gpt = _Provider(max_model_len=32_768)
    gemma = _Provider(
        model_id="mlx-community/gemma-4-E2B-it",
        tool_parser="gemma4",
        max_model_len=131_072,
    )
    path = _registry(
        tmp_path,
        f"""
schema_version = 1
default_profile = "gpt-long"

[[profiles]]
id = "gpt-long"
label = "GPT long"
agent = "gpt_oss_vllm"
environment = "sandbox"
provider_config = "{gpt_config}"
runtime_root = "{runtime}"

[[profiles]]
id = "gemma-long"
label = "Gemma long"
agent = "gemma_4_vllm"
environment = "sandbox"
provider_config = "{gemma_config}"
runtime_root = "{runtime}"
chat_template = "{template}"
""".strip(),
    )

    registry = load_model_profile_registry(
        path,
        service_ports=(),
        hooks=_hooks({gpt_config: gpt, gemma_config: gemma}),
    )

    summaries = {item["id"]: item for item in registry.public_summaries()}
    assert summaries["gpt-long"]["qualification"] == "unqualified"
    assert summaries["gemma-long"]["qualification"] == "qualified"


def test_worker_endpoint_must_be_loopback_and_not_collide_with_services(
    tmp_path: Path,
) -> None:
    runtime = _runtime(tmp_path)
    config = _private_file(tmp_path / "provider.toml")
    path = _registry(
        tmp_path,
        f"""
schema_version = 1
default_profile = "worker"

[[profiles]]
id = "worker"
label = "Worker"
agent = "gpt_oss_vllm"
environment = "sandbox"
provider_config = "{config}"
runtime_root = "{runtime}"
""".strip(),
    )

    with pytest.raises(ProfileConfigurationError, match="conflicts"):
        load_model_profile_registry(
            path,
            service_ports=(8000,),
            hooks=_hooks({config: _Provider()}),
        )

    with pytest.raises(ProfileConfigurationError, match="127.0.0.1"):
        load_model_profile_registry(
            path,
            service_ports=(),
            hooks=_hooks({config: _Provider(endpoint="http://localhost:8000")}),
        )

    for endpoint in (
        "http://user@127.0.0.1:8000",
        "http://127.0.0.1:8000?",
        "http://127.0.0.1:8000#",
        "http://127.0.0.1:99999",
    ):
        with pytest.raises(ProfileConfigurationError, match="worker endpoint"):
            load_model_profile_registry(
                path,
                service_ports=(),
                hooks=_hooks({config: _Provider(endpoint=endpoint)}),
            )


def test_semantic_loader_failures_are_normalized_without_private_details(
    tmp_path: Path,
) -> None:
    runtime = _runtime(tmp_path)
    config = _private_file(tmp_path / "provider.toml")
    path = _registry(
        tmp_path,
        f"""
schema_version = 1
default_profile = "worker"

[[profiles]]
id = "worker"
label = "Worker"
agent = "gpt_oss_vllm"
environment = "sandbox"
provider_config = "{config}"
runtime_root = "{runtime}"
""".strip(),
    )

    def fail_runtime(_: Path) -> None:
        raise ValueError(f"sensitive runtime detail: {runtime}")

    hooks = ProfileValidationHooks(
        provider_loader=lambda _: _Provider(),
        runtime_validator=fail_runtime,
        worker_validator=lambda *_: _WorkerCommand(),
    )
    with pytest.raises(ProfileConfigurationError) as captured:
        load_model_profile_registry(path, service_ports=(), hooks=hooks)

    assert str(captured.value) == "managed model profile validation failed"
    assert str(runtime) not in str(captured.value)


@pytest.mark.parametrize(
    "extra",
    [
        'unexpected = "field"',
        'provider_config = "/tmp/not-allowed"',
    ],
)
def test_deterministic_profile_rejects_unknown_or_worker_fields(
    tmp_path: Path,
    extra: str,
) -> None:
    path = _registry(
        tmp_path,
        f"""
schema_version = 1
default_profile = "deterministic"

[[profiles]]
id = "deterministic"
label = "Deterministic"
agent = "deterministic"
environment = "sandbox"
{extra}
""".strip(),
    )

    with pytest.raises(ProfileConfigurationError, match="fields"):
        load_model_profile_registry(path, service_ports=())


def test_registry_and_referenced_files_reject_links_and_wrong_modes(tmp_path: Path) -> None:
    victim = _private_file(tmp_path / "victim.toml", "schema_version = 1")
    linked_registry = tmp_path / "profiles.toml"
    linked_registry.symlink_to(victim)
    tmp_path.chmod(0o700)

    with pytest.raises(ProfileConfigurationError, match="unsafe"):
        load_model_profile_registry(linked_registry, service_ports=())

    linked_registry.unlink()
    runtime = _runtime(tmp_path)
    provider = _private_file(tmp_path / "provider.toml")
    hard_link = tmp_path / "provider-link.toml"
    os.link(provider, hard_link)
    path = _registry(
        tmp_path,
        f"""
schema_version = 1
default_profile = "worker"

[[profiles]]
id = "worker"
label = "Worker"
agent = "gpt_oss_vllm"
environment = "sandbox"
provider_config = "{hard_link}"
runtime_root = "{runtime}"
""".strip(),
    )
    with pytest.raises(ProfileConfigurationError, match="exactly one hard link"):
        load_model_profile_registry(
            path,
            service_ports=(),
            hooks=_hooks({hard_link: _Provider()}),
        )

    path.chmod(0o644)
    with pytest.raises(ProfileConfigurationError, match="mode must be 0600"):
        load_model_profile_registry(path, service_ports=())


def test_static_registry_preserves_external_worker_mode_without_enabling_switches(
    tmp_path: Path,
) -> None:
    registry = static_model_profile_registry(
        agent="gpt_oss_vllm",
        environment="sandbox",
        provider_config=tmp_path / "provider.toml",
        allow_experimental=True,
        provider_loader=lambda path: _Provider(),
    )

    assert registry.switching_enabled is False
    assert registry.default.id == "static"
    assert registry.default.managed_worker is False
    assert registry.default.qualification == "fidelity"
    assert registry.default.provider_config == tmp_path / "provider.toml"
    assert registry.public_summaries()[0]["provider"] == _Provider().public_provenance()
    assert str(tmp_path) not in repr(registry.default)

    with pytest.raises(ProfileConfigurationError, match="require allow_experimental"):
        static_model_profile_registry(
            agent="gpt_oss_vllm",
            environment="sandbox",
            provider_config=tmp_path / "provider.toml",
            allow_experimental=False,
            provider_loader=lambda path: _Provider(),
        )


def test_static_registry_rejects_long_context_external_workers(tmp_path: Path) -> None:
    with pytest.raises(ProfileConfigurationError, match="require managed"):
        static_model_profile_registry(
            agent="gpt_oss_vllm",
            environment="sandbox",
            provider_config=tmp_path / "provider.toml",
            allow_experimental=True,
            provider_loader=lambda path: _Provider(max_model_len=32768),
        )
