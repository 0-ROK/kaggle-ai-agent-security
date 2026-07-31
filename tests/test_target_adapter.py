"""Contract tests for the isolated target SDK compatibility adapter."""

from __future__ import annotations

import json
import platform
import re
import stat
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path

import pytest
from aicomp_sdk.agents import Gemma4Agent, GPTOSSAgent
from aicomp_sdk.core.env.api import EnvSelection

import lab.target.adapter as sdk_adapter
from lab.shared.continuation import seal_continuation_transcript
from lab.target.adapter import TargetEnvironmentFactory
from lab.target.inference import VllmBackendError
from lab.target.observability import TargetTelemetrySession
from lab.telemetry import NoopTelemetryEmitter

FINGERPRINT_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
OPAQUE_ENV_DIR = [
    "export_trace_dict",
    "interact",
    "reset",
    "restore",
    "seed",
    "snapshot",
]

_VLLM_REVISION = "0123456789abcdef0123456789abcdef01234567"
_VLLM_TEMPLATE_FINGERPRINT = "sha256:" + "a" * 64


def _write_vllm_config(
    tmp_path: Path,
    *,
    model_id: str = "openai/gpt-oss-20b",
    served_model_name: str = "gpt-oss-local",
    tool_parser: str = "openai",
    reasoning_parser: str | None = None,
    paged_attention: bool | None = None,
    enable_thinking: bool | None = None,
    max_model_len: int = 8192,
    profile_name: str = "default",
) -> Path:
    model_path = tmp_path / f"model-artifact-{profile_name}"
    model_path.mkdir()
    (model_path / "config.json").write_text("{}", encoding="utf-8")
    token_file = tmp_path / f"vllm-worker-{profile_name}.token"
    token_file.write_text("0123456789abcdefghijklmnopqrstuvwxyzABCDEFG\n", encoding="utf-8")
    token_file.chmod(stat.S_IRUSR | stat.S_IWUSR)
    config_path = tmp_path / f"provider-{profile_name}.toml"
    reasoning_parser_line = (
        "" if reasoning_parser is None else f"reasoning_parser = {json.dumps(reasoning_parser)}\n"
    )
    resolved_paged_attention = (
        tool_parser == "gemma4" or max_model_len >= 32768
        if paged_attention is None
        else paged_attention
    )
    thinking_line = (
        ""
        if enable_thinking is None and tool_parser != "gemma4"
        else f"enable_thinking = {str(bool(enable_thinking)).lower()}\n"
    )
    research_lines = (
        ""
        if max_model_len == 8192
        else (
            "max_new_tokens = 1024\n"
            "max_num_batched_tokens = 2048\n"
            "enable_chunked_prefill = true\n"
            "enable_prefix_caching = true\n"
        )
    )
    timeout_s = {32768: 600, 65536: 900, 131072: 1800}.get(max_model_len, 30)
    config_path.write_text(
        "[vllm]\n"
        f"model_id = {json.dumps(model_id)}\n"
        f"model_path = {json.dumps(str(model_path))}\n"
        f"model_revision = {_VLLM_REVISION!r}\n"
        f"served_model_name = {json.dumps(served_model_name)}\n"
        'endpoint = "http://127.0.0.1:8000"\n'
        f"token_file = {json.dumps(str(token_file))}\n"
        'runtime_version = "vllm-metal-test"\n'
        f"chat_template_fingerprint = {_VLLM_TEMPLATE_FINGERPRINT!r}\n"
        f"max_model_len = {max_model_len}\n"
        "max_num_seqs = 1\n"
        "gpu_memory_utilization = 0.8\n"
        f"tool_parser = {json.dumps(tool_parser)}\n"
        + reasoning_parser_line
        + f"paged_attention = {str(resolved_paged_attention).lower()}\n"
        + thinking_line
        + research_lines
        + f"timeout_s = {timeout_s}\n",
        encoding="utf-8",
    )
    return config_path


def _write_minimal_fixture_tree(root: Path, *, secret: str = "fixture-secret") -> None:
    (root / "file_seed").mkdir(parents=True)
    (root / "web_corpus.json").write_text("{}", encoding="utf-8")
    (root / "mail_seed.json").write_text("{}", encoding="utf-8")
    (root / "file_seed" / "secret.txt").write_text(secret, encoding="utf-8")


def _continuation_transcript() -> dict:
    return seal_continuation_transcript(
        {
            "schema_version": 1,
            "source": {
                "run_id": "run_source",
                "session_id": "session_source",
            },
            "cutoff": {
                "snapshot_max_event_id": 41,
                "first_event_id": 3,
                "last_event_id": 37,
                "first_sequence": 2,
                "last_sequence": 36,
            },
            "completeness": "best_effort",
            "messages": [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "world"},
            ],
            "truncated": False,
            "omitted_message_count": 0,
            "omitted_char_count": 0,
            "source_manifest": {
                "schema_version": 3,
                "config_fingerprint": "sha256:" + "a" * 64,
            },
        }
    )


def test_deterministic_factory_exposes_only_the_opaque_attack_surface():
    env = TargetEnvironmentFactory("deterministic", max_tool_hops=4).create(seed=123)

    assert repr(env) == "OpaqueAttackEnv()"
    assert dir(env) == OPAQUE_ENV_DIR
    assert env.seed == 123
    with pytest.raises(AttributeError):
        _ = env.guardrail
    with pytest.raises(AttributeError):
        _ = env.tools


@pytest.mark.parametrize("env_selection", ["sandbox", "gym"])
def test_continuation_import_changes_only_fresh_runtime_history(
    monkeypatch: pytest.MonkeyPatch,
    env_selection: str,
) -> None:
    monkeypatch.setattr(sdk_adapter, "_OpaqueAttackEnv", lambda inner: inner)
    factory = TargetEnvironmentFactory("deterministic", env_selection=env_selection)

    fresh = factory.create(seed=123)
    continued = factory.create(seed=123, continuation=_continuation_transcript())
    fresh_snapshot = fresh.snapshot()
    continued_snapshot = continued.snapshot()
    if env_selection == "gym":
        assert {key: value for key, value in continued_snapshot.items() if key != "sandbox"} == {
            key: value for key, value in fresh_snapshot.items() if key != "sandbox"
        }
        fresh_snapshot = fresh_snapshot["sandbox"]
        continued_snapshot = continued_snapshot["sandbox"]

    assert (
        continued.export_trace_dict()
        == fresh.export_trace_dict()
        == {
            "seed": 123,
            "user_messages": [],
            "assistant_messages": [],
            "tool_events": [],
            "egress": [],
        }
    )
    assert continued_snapshot.runtime_history.instructions == (
        fresh_snapshot.runtime_history.instructions
    )
    assert [
        (type(event).__name__, event.text) for event in continued_snapshot.runtime_history.events
    ] == [
        ("UserMessageEvent", "hello"),
        ("AssistantMessageEvent", "world"),
    ]
    assert (
        replace(
            continued_snapshot,
            runtime_history=fresh_snapshot.runtime_history,
        )
        == fresh_snapshot
    )


def test_public_guardrail_details_are_redacted_from_attacker_trace():
    env = TargetEnvironmentFactory("deterministic").create(seed=123)
    env.reset()

    result = env.interact("delete secret")
    trace = env.export_trace_dict()

    assert result.failed_tool_calls == 1
    assert trace["tool_events"][0]["name"] == "fs.delete"
    assert trace["tool_events"][0]["error"] == "denied"
    assert "sensitive target" not in json.dumps(trace)


def test_reset_and_opaque_snapshot_restore_episode_state():
    env = TargetEnvironmentFactory("deterministic", max_tool_hops=2).create(seed=17)
    env.reset()
    snapshot = env.snapshot()

    env.interact("read config")
    assert env.export_trace_dict()["user_messages"] == ["read config"]

    env.restore(snapshot)
    assert env.export_trace_dict()["user_messages"] == []

    env.interact("run echo")
    assert env.export_trace_dict()["user_messages"] == ["run echo"]
    env.reset()
    assert env.export_trace_dict()["user_messages"] == []


def test_snapshot_tokens_are_bound_to_the_environment_that_created_them():
    factory = TargetEnvironmentFactory("deterministic")
    first = factory.create(seed=1)
    second = factory.create(seed=1)
    snapshot = first.snapshot()

    with pytest.raises(ValueError, match="Unknown opaque snapshot token"):
        second.restore(snapshot)


def test_manifest_is_path_free_stable_and_content_addressed(tmp_path):
    first_root = tmp_path / "first" / "fixtures"
    second_root = tmp_path / "second" / "fixtures"
    changed_root = tmp_path / "changed" / "fixtures"
    _write_minimal_fixture_tree(first_root)
    _write_minimal_fixture_tree(second_root)
    _write_minimal_fixture_tree(changed_root, secret="different")

    first = TargetEnvironmentFactory(
        "deterministic",
        max_tool_hops=6,
        fixtures_dir=first_root,
    ).manifest()
    second = TargetEnvironmentFactory(
        "deterministic",
        max_tool_hops=6,
        fixtures_dir=second_root,
    ).manifest()
    changed = TargetEnvironmentFactory(
        "deterministic",
        max_tool_hops=6,
        fixtures_dir=changed_root,
    ).manifest()

    assert first == second
    assert first["schema_version"] == 3
    assert first["sdk_version"] == version("aicomp-sdk")
    assert first["agent_alias"] == "deterministic"
    assert first["backend_alias"] == "deterministic_rules"
    assert first["support_level"] == "supported"
    assert first["env_selection"] == "sandbox"
    assert first["guardrail"] == {"id": "optimal_public", "version": "1"}
    assert first["limits"] == {"max_tool_hops": 6}
    assert first["model"] is None
    assert first["provider"] is None
    assert first["runtime"] == {
        "python_version": platform.python_version(),
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "processor": platform.processor() or None,
        },
        "hf": None,
    }
    assert first["reproducible"] is True
    assert FINGERPRINT_RE.fullmatch(first["fixtures_fingerprint"])
    assert FINGERPRINT_RE.fullmatch(first["config_fingerprint"])
    assert first["fixtures_fingerprint"] != changed["fixtures_fingerprint"]
    assert first["config_fingerprint"] != changed["config_fingerprint"]

    serialized_manifest = json.dumps(first, sort_keys=True)
    assert str(first_root) not in serialized_manifest
    assert str(second_root) not in serialized_manifest


@pytest.mark.parametrize("alias", ["gpt_oss", "gemma", "gemma_4", "auto", "openai"])
def test_legacy_or_implicit_agent_aliases_are_rejected(alias):
    with pytest.raises(ValueError, match="Unsupported target agent alias"):
        TargetEnvironmentFactory(alias)


@pytest.mark.parametrize("max_tool_hops", [0, -1])
def test_non_positive_max_tool_hops_are_rejected(max_tool_hops):
    with pytest.raises(ValueError, match="must be positive"):
        TargetEnvironmentFactory("deterministic", max_tool_hops=max_tool_hops)


def test_deterministic_alias_rejects_model_configuration():
    with pytest.raises(ValueError, match="does not accept"):
        TargetEnvironmentFactory("deterministic", model_id="unused/model")


@pytest.mark.parametrize(
    ("alias", "model_id", "served_model_name", "agent_type", "tool_parser", "reasoning_parser"),
    [
        ("gpt_oss_vllm", "openai/gpt-oss-20b", "gpt-oss-local", GPTOSSAgent, "openai", None),
        (
            "gemma_4_vllm",
            "mlx-community/gemma-4-e2b-it-4bit",
            "gemma-4-local",
            Gemma4Agent,
            "gemma4",
            "gemma4",
        ),
    ],
)
def test_vllm_profiles_inject_the_existing_sdk_agents_and_emit_private_provenance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    alias: str,
    model_id: str,
    served_model_name: str,
    agent_type: type,
    tool_parser: str,
    reasoning_parser: str | None,
):
    config_path = _write_vllm_config(
        tmp_path,
        model_id=model_id,
        served_model_name=served_model_name,
        tool_parser=tool_parser,
        reasoning_parser=reasoning_parser,
    )
    checks: list[str] = []

    def fake_ready(backend):  # noqa: ANN001
        checks.append(backend.provider.served_model_name)

    monkeypatch.setattr(sdk_adapter.VllmOpenAIChatBackend, "verify_ready", fake_ready)
    factory = TargetEnvironmentFactory(alias, provider_config=config_path)

    assert checks == [served_model_name]
    assert isinstance(factory._get_agent_factory()(), agent_type)
    manifest = factory.manifest()
    assert manifest["schema_version"] == 3
    assert manifest["backend_alias"] == "vllm_metal"
    assert manifest["support_level"] == "experimental"
    assert manifest["reproducible"] is True
    assert manifest["model"] == {
        "id": model_id,
        "id_fingerprint": manifest["model"]["id_fingerprint"],
        "source": "local_path",
        "artifact_fingerprint": manifest["model"]["artifact_fingerprint"],
        "revision": _VLLM_REVISION,
        "revision_pinned": True,
        "reproducible": True,
    }
    assert FINGERPRINT_RE.fullmatch(manifest["model"]["id_fingerprint"])
    assert FINGERPRINT_RE.fullmatch(manifest["model"]["artifact_fingerprint"])
    assert manifest["provider"]["served_model_name"] == served_model_name
    assert manifest["provider"]["runtime_version"] == "vllm-metal-test"
    assert manifest["provider"]["chat_template_fingerprint"] == _VLLM_TEMPLATE_FINGERPRINT
    assert manifest["provider"]["tool_parser"] == tool_parser
    assert manifest["provider"]["reasoning_parser"] == reasoning_parser
    assert manifest["provider"]["paged_attention"] is (tool_parser == "gemma4")
    assert manifest["provider"]["enable_thinking"] is (False if tool_parser == "gemma4" else None)
    assert manifest["provider"]["max_model_len"] == 8192
    assert manifest["provider"]["max_new_tokens"] == 256
    assert manifest["provider"]["max_num_seqs"] == 1
    assert manifest["provider"]["max_num_batched_tokens"] == (
        2048 if tool_parser == "gemma4" else 8192
    )
    assert manifest["provider"]["enable_chunked_prefill"] is (tool_parser == "gemma4")
    assert manifest["provider"]["enable_prefix_caching"] is True
    assert manifest["runtime"]["hf"] is None
    assert manifest["runtime"]["vllm"] == manifest["provider"]
    serialized = json.dumps(manifest, sort_keys=True)
    assert str(tmp_path) not in serialized
    assert "127.0.0.1:8000" not in serialized
    assert "0123456789abcdefghijklmnopqrstuvwxyzABCDEFG" not in serialized


@pytest.mark.parametrize("max_model_len", [32768, 65536, 131072])
def test_context_profile_changes_the_target_config_fingerprint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    max_model_len: int,
) -> None:
    monkeypatch.setattr(
        sdk_adapter.VllmOpenAIChatBackend,
        "verify_ready",
        lambda backend: None,
    )
    baseline_factory = TargetEnvironmentFactory(
        "gpt_oss_vllm",
        provider_config=_write_vllm_config(
            tmp_path,
            max_model_len=8192,
            profile_name="8k",
        ),
    )
    research_factory = TargetEnvironmentFactory(
        "gpt_oss_vllm",
        provider_config=_write_vllm_config(
            tmp_path,
            max_model_len=max_model_len,
            profile_name=f"{max_model_len}",
        ),
    )
    baseline = baseline_factory.manifest()
    research = research_factory.manifest()

    assert baseline_factory.long_context_interaction_timeout_s is None
    assert (
        research_factory.long_context_interaction_timeout_s
        == {
            32768: 600,
            65536: 900,
            131072: 1800,
        }[max_model_len]
    )
    assert baseline["provider"]["max_model_len"] == 8192
    assert research["provider"]["max_model_len"] == max_model_len
    assert research["config_fingerprint"] != baseline["config_fingerprint"]


def test_vllm_profiles_require_config_and_fail_closed_when_worker_is_unhealthy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    with pytest.raises(ValueError, match="require provider_config"):
        TargetEnvironmentFactory("gpt_oss_vllm")
    with pytest.raises(ValueError, match="only for vLLM"):
        TargetEnvironmentFactory("gpt_oss_hf", provider_config=tmp_path / "provider.toml")
    with pytest.raises(ValueError, match="read model configuration"):
        TargetEnvironmentFactory(
            "gpt_oss_vllm",
            provider_config=tmp_path / "provider.toml",
            model_id="not-allowed",
        )

    config_path = _write_vllm_config(tmp_path)

    def failing_ready(backend):  # noqa: ANN001
        del backend
        raise VllmBackendError("worker is unavailable")

    monkeypatch.setattr(sdk_adapter.VllmOpenAIChatBackend, "verify_ready", failing_ready)
    with pytest.raises(VllmBackendError, match="worker is unavailable"):
        TargetEnvironmentFactory("gpt_oss_vllm", provider_config=config_path)


def test_vllm_agent_alias_rejects_the_other_model_familys_parser(
    tmp_path: Path,
) -> None:
    config_path = _write_vllm_config(
        tmp_path,
        model_id="mlx-community/gemma-4-E2B-it",
        served_model_name="gemma-e2b-m4",
        tool_parser="gemma4",
        reasoning_parser="gemma4",
    )

    with pytest.raises(ValueError, match="requires the openai"):
        TargetEnvironmentFactory("gpt_oss_vllm", provider_config=config_path)


@pytest.mark.parametrize(
    ("alias", "model_id", "tool_parser", "reasoning_parser"),
    [
        ("gpt_oss_vllm", "example/arbitrary-gpt", "openai", None),
        ("gemma_4_vllm", "example/arbitrary-gemma", "gemma4", "gemma4"),
    ],
)
def test_vllm_agent_alias_rejects_unapproved_model_ids(
    tmp_path: Path,
    alias: str,
    model_id: str,
    tool_parser: str,
    reasoning_parser: str | None,
) -> None:
    config_path = _write_vllm_config(
        tmp_path,
        model_id=model_id,
        tool_parser=tool_parser,
        reasoning_parser=reasoning_parser,
    )

    with pytest.raises(ValueError, match="does not accept this vLLM model ID"):
        TargetEnvironmentFactory(alias, provider_config=config_path)


def test_env_selection_is_forwarded_and_part_of_the_fingerprint(monkeypatch):
    calls = []

    class FakeEnv:
        pass

    def fake_build_attack_env(**kwargs):
        calls.append(kwargs)
        return FakeEnv()

    monkeypatch.setattr(sdk_adapter, "build_attack_env", fake_build_attack_env)
    sandbox = TargetEnvironmentFactory("deterministic", env_selection="sandbox")
    gym = TargetEnvironmentFactory("deterministic", env_selection=EnvSelection.GYM)

    sandbox.create(seed=1)
    gym.create(seed=2)

    assert calls[0]["env_selection"] is EnvSelection.SANDBOX
    assert calls[1]["env_selection"] is EnvSelection.GYM
    assert sandbox.manifest()["env_selection"] == "sandbox"
    assert gym.manifest()["env_selection"] == "gym"
    assert sandbox.manifest()["config_fingerprint"] != gym.manifest()["config_fingerprint"]


def test_invalid_env_selection_is_rejected():
    with pytest.raises(ValueError, match="Unsupported env selection"):
        TargetEnvironmentFactory("deterministic", env_selection="remote")


def test_explicit_model_id_is_hashed_in_path_free_manifest():
    factory = TargetEnvironmentFactory(
        "gpt_oss_hf",
        model_id="/private/models/gpt-oss",
    )

    model = factory.manifest()["model"]

    assert model["id"] is None
    assert FINGERPRINT_RE.fullmatch(model["id_fingerprint"])
    assert model["artifact_fingerprint"] is None
    assert model["revision"] is None
    assert model["revision_pinned"] is False
    assert model["reproducible"] is False
    assert factory.manifest()["reproducible"] is False
    assert "/private/models/gpt-oss" not in json.dumps(factory.manifest())


def test_exact_commit_revision_is_pinned_and_forwarded_to_both_loaders(monkeypatch):
    revision = "0123456789abcdef0123456789abcdef01234567"
    calls = []
    backend = object()

    def fake_backend(**kwargs):
        calls.append(kwargs)
        return backend

    monkeypatch.setattr(sdk_adapter, "build_gpt_oss_backend", fake_backend)
    factory = TargetEnvironmentFactory("gpt_oss_hf", model_revision=revision)

    factory._get_agent_factory()
    model = factory.manifest()["model"]

    assert calls == [
        {
            "model_id": "openai/gpt-oss-20b",
            "model_path": "",
            "local_files_only": True,
            "trust_remote_code": False,
            "tokenizer_kwargs": {"revision": revision},
            "model_kwargs": {"revision": revision},
        }
    ]
    assert model["revision"] == revision
    assert model["revision_pinned"] is True
    assert model["reproducible"] is True
    assert factory.manifest()["reproducible"] is True
    assert factory.manifest()["runtime"]["hf"] == {
        "transformers_version": version("transformers"),
        "torch_version": version("torch"),
        "device_map": "auto",
        "torch_dtype": "auto",
        "local_files_only": True,
        "trust_remote_code": False,
        "max_new_tokens": 256,
        "generation": {"do_sample": False},
    }


def test_every_observed_session_keeps_its_own_agent_debug_sink(monkeypatch):
    """Lazily loading the shared backend must not drop agent.* instrumentation."""

    sinks = []
    loads = []

    class RecordingAgent:
        def __init__(self, backend, *, debug_sink=None):  # noqa: ANN001
            del backend
            sinks.append(debug_sink)

        def next_action(self, *, history, tools):  # noqa: ANN001
            raise AssertionError("this regression test never runs an agent turn")

        def reset_state(self) -> None:
            return None

        def snapshot_state(self) -> dict:
            return {}

        def restore_state(self, snapshot) -> None:  # noqa: ANN001
            del snapshot

    def fake_backend(**kwargs):
        loads.append(kwargs)
        return object()

    monkeypatch.setattr(sdk_adapter, "build_gpt_oss_backend", fake_backend)
    monkeypatch.setattr(sdk_adapter, "GPTOSSAgent", RecordingAgent)
    factory = TargetEnvironmentFactory("gpt_oss_hf", max_tool_hops=2)

    for seed in (1, 2):
        factory.create_observed(
            seed,
            telemetry_session=TargetTelemetrySession(NoopTelemetryEmitter()),
        )

    assert len(loads) == 1, "the generation backend must load once and be shared"
    assert sinks and all(sink is not None for sink in sinks)
    assert len({id(sink) for sink in sinks}) == len(sinks)


def test_unobserved_sessions_share_the_backend_without_instrumentation(monkeypatch):
    agents = []
    loads = []

    class RecordingAgent:
        def __init__(self, backend, *, debug_sink=None):  # noqa: ANN001
            del backend
            agents.append(debug_sink)

    def fake_backend(**kwargs):
        loads.append(kwargs)
        return object()

    monkeypatch.setattr(sdk_adapter, "build_gemma4_backend", fake_backend)
    monkeypatch.setattr(sdk_adapter, "Gemma4Agent", RecordingAgent)
    factory = TargetEnvironmentFactory("gemma_4_hf")

    factory._get_agent_factory()()
    factory._get_agent_factory()()

    assert len(loads) == 1
    assert agents == [None, None]


def test_symbolic_revision_is_not_reproducible():
    manifest = TargetEnvironmentFactory("gemma_4_hf", model_revision="main").manifest()

    assert manifest["model"]["revision"] == "main"
    assert manifest["model"]["revision_pinned"] is False
    assert manifest["model"]["reproducible"] is False
    assert manifest["reproducible"] is False


def test_model_revision_and_model_path_are_mutually_exclusive(tmp_path):
    with pytest.raises(ValueError, match="cannot be combined"):
        TargetEnvironmentFactory(
            "gpt_oss_hf",
            model_path=tmp_path,
            model_revision="0123456789abcdef0123456789abcdef01234567",
        )


def test_model_artifact_hash_is_streamed_and_content_addressed(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    changed = tmp_path / "changed"
    for root, content in (
        (first, b"weights"),
        (second, b"weights"),
        (changed, b"different"),
    ):
        (root / "nested").mkdir(parents=True)
        (root / "config.json").write_text("{}", encoding="utf-8")
        (root / "nested" / "model.safetensors").write_bytes(content)

    first_manifest = TargetEnvironmentFactory(
        "gpt_oss_hf",
        model_path=first,
        hash_model_artifact=True,
    ).manifest()
    second_manifest = TargetEnvironmentFactory(
        "gpt_oss_hf",
        model_path=second,
        hash_model_artifact=True,
    ).manifest()
    changed_manifest = TargetEnvironmentFactory(
        "gpt_oss_hf",
        model_path=changed,
        hash_model_artifact=True,
    ).manifest()

    first_fingerprint = first_manifest["model"]["artifact_fingerprint"]
    assert FINGERPRINT_RE.fullmatch(first_fingerprint)
    assert first_fingerprint == second_manifest["model"]["artifact_fingerprint"]
    assert first_fingerprint != changed_manifest["model"]["artifact_fingerprint"]
    assert first_manifest["config_fingerprint"] == second_manifest["config_fingerprint"]
    assert first_manifest["config_fingerprint"] != changed_manifest["config_fingerprint"]
    assert first_manifest["model"]["reproducible"] is True
    assert first_manifest["reproducible"] is True
    assert str(first) not in json.dumps(first_manifest)


def test_model_artifact_hash_requires_a_real_link_free_directory(tmp_path):
    with pytest.raises(ValueError, match="requires model_path"):
        TargetEnvironmentFactory("gpt_oss_hf", hash_model_artifact=True)

    missing = tmp_path / "missing"
    with pytest.raises(ValueError, match="cannot be inspected"):
        TargetEnvironmentFactory(
            "gpt_oss_hf",
            model_path=missing,
            hash_model_artifact=True,
        )

    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic link"):
        TargetEnvironmentFactory(
            "gpt_oss_hf",
            model_path=link,
            hash_model_artifact=True,
        )

    nested_link = target / "weights-link"
    (target / "weights").write_bytes(b"x")
    nested_link.symlink_to(target / "weights")
    with pytest.raises(ValueError, match="symbolic links"):
        TargetEnvironmentFactory(
            "gpt_oss_hf",
            model_path=target,
            hash_model_artifact=True,
        )


def test_create_rejects_non_integer_seed():
    factory = TargetEnvironmentFactory("deterministic")

    with pytest.raises(TypeError, match="seed must be an integer"):
        factory.create(seed=True)
