"""Contracts for the separately managed pinned vLLM-Metal worker."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from lab.target.inference import VllmProviderConfig
from tools import vllm_metal_worker

TOKEN = "Abcdefghijklmnopqrstuvwxyz0123456789-_Token"
REVISION = "0123456789abcdef0123456789abcdef01234567"
TEMPLATE_FINGERPRINT = "sha256:" + "a" * 64
DEPENDENCY_DIGEST = "sha256:" + "b" * 64
INSTALLED_DIGEST = "sha256:" + "c" * 64


def _package_versions() -> dict[str, str]:
    return {
        "vllm_version": vllm_metal_worker.PINNED_RUNTIME.vllm_version,
        "vllm_metal_version": vllm_metal_worker.PINNED_RUNTIME.vllm_metal_version,
        "transformers_version": vllm_metal_worker.PINNED_RUNTIME.transformers_version,
    }


def _installed_facts_json() -> str:
    return json.dumps(
        {
            "python_version": "3.12.13",
            "architecture": "arm64",
            **_package_versions(),
        },
        separators=(",", ":"),
    )


def _provider(
    tmp_path: Path,
    *,
    model_id: str = "openai/gpt-oss-20b",
    served_model_name: str = "gpt-oss-m4",
    tool_parser: str = "openai",
    reasoning_parser: str | None = None,
    template_fingerprint: str = TEMPLATE_FINGERPRINT,
    paged_attention: bool = False,
    enable_thinking: bool | None = None,
    max_model_len: int = 8192,
    max_num_batched_tokens: int | None = None,
    enable_chunked_prefill: bool | None = None,
    enable_prefix_caching: bool | None = None,
    max_new_tokens: int | None = None,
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
        runtime_version=vllm_metal_worker.PINNED_RUNTIME.runtime_version,
        chat_template_fingerprint=template_fingerprint,
        max_model_len=max_model_len,
        max_num_seqs=1,
        max_num_batched_tokens=(
            (2048 if paged_attention else 8192)
            if max_num_batched_tokens is None
            else max_num_batched_tokens
        ),
        gpu_memory_utilization=0.8,
        tool_parser=tool_parser,
        timeout_s=(
            {32768: 600, 65536: 900, 131072: 1800}.get(max_model_len, 300)
            if timeout_s is None
            else timeout_s
        ),
        reasoning_parser=reasoning_parser,
        paged_attention=paged_attention,
        enable_thinking=enable_thinking,
        enable_chunked_prefill=(
            paged_attention if enable_chunked_prefill is None else enable_chunked_prefill
        ),
        enable_prefix_caching=(True if enable_prefix_caching is None else enable_prefix_caching),
        max_new_tokens=(
            (1024 if max_model_len >= 32768 else 256) if max_new_tokens is None else max_new_tokens
        ),
    )


def _write_native_metal_artifacts(metal_source: Path) -> None:
    artifact_directory = metal_source / "vllm_metal" / "metal"
    artifact_directory.mkdir(parents=True, exist_ok=True)
    (artifact_directory / "_paged_ops.cpython-312-darwin.so").write_bytes(b"native")
    (artifact_directory / "paged_ops.metallib").write_bytes(b"shader")


def test_pinned_source_lock_has_immutable_revisions_and_a_truthful_runtime_label() -> None:
    runtime = vllm_metal_worker.PINNED_RUNTIME

    assert runtime.metal_tag == "v0.3.0.dev20260727065722"
    assert runtime.metal_revision == "b2e856256977cd43afaad69feacabdf363eb7209"
    assert runtime.vllm_tag == "v0.26.0"
    assert runtime.vllm_revision == "568afb3a13806beb53bb2e6bd518269357b237c0"
    assert runtime.vllm_version == "0.26.0"
    assert runtime.vllm_metal_version == "0.3.0"
    assert runtime.transformers_version == "5.12.1"
    assert runtime.runtime_version == ("vllm-metal-source-b2e856256977+vllm-source-568afb3a1380")
    assert vllm_metal_worker.DEFAULT_RUNTIME_ROOT.name == (
        "vllm-metal-v0.3.0.dev20260727065722-vllm-v0.26.0"
    )


def test_runtime_probe_uses_the_final_json_record_after_vllm_import_logs() -> None:
    facts = vllm_metal_worker._runtime_facts(
        "INFO platform plugin metal is activated\n"
        '{"python_version":"3.12.13","architecture":"arm64"}\n'
    )

    assert facts == {"python_version": "3.12.13", "architecture": "arm64"}


def test_gpt_serve_command_is_loopback_offline_single_sequence_and_redacted(tmp_path: Path) -> None:
    provider = _provider(tmp_path)
    command = vllm_metal_worker.build_serve_command(
        provider,
        runtime_root=tmp_path / "runtime",
    )

    assert command.argv == (
        str(tmp_path / "runtime" / "worker-venv" / "bin" / "vllm"),
        "serve",
        str(provider.model_path),
        "--host",
        "127.0.0.1",
        "--port",
        "8000",
        "--served-model-name",
        "gpt-oss-m4",
        "--max-model-len",
        "8192",
        "--max-num-seqs",
        "1",
        "--max-num-batched-tokens",
        "8192",
        "--gpu-memory-utilization",
        "0.8",
        "--no-enable-chunked-prefill",
        "--enable-prefix-caching",
        "--enable-prompt-tokens-details",
        "--enable-auto-tool-choice",
        "--tool-call-parser",
        "openai",
    )
    assert command.environment == {
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "VLLM_METAL_USE_PAGED_ATTENTION": "0",
        "VLLM_API_KEY": TOKEN,
    }
    assert TOKEN not in command.argv
    assert TOKEN not in repr(command)
    rendered = command.redacted()
    assert TOKEN not in rendered
    assert str(provider.model_path) not in rendered
    assert "<model-artifact>" in rendered


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("max_new_tokens", 1024, "8K fidelity"),
        ("max_num_batched_tokens", 4096, "max_num_batched_tokens 8192"),
        ("enable_prefix_caching", False, "8K fidelity"),
    ],
)
def test_gpt_8k_worker_rejects_tampered_fidelity_settings(
    tmp_path: Path,
    field: str,
    value: object,
    message: str,
) -> None:
    provider = _provider(tmp_path)
    object.__setattr__(provider, field, value)

    with pytest.raises(vllm_metal_worker.WorkerConfigurationError, match=message):
        vllm_metal_worker.build_serve_command(
            provider,
            runtime_root=tmp_path / "runtime",
        )


@pytest.mark.parametrize("max_model_len", [32768, 65536, 131072])
def test_gpt_long_context_profiles_use_paged_chunked_prefix_cached_serving(
    tmp_path: Path,
    max_model_len: int,
) -> None:
    provider = _provider(
        tmp_path,
        paged_attention=True,
        max_model_len=max_model_len,
    )

    command = vllm_metal_worker.build_serve_command(
        provider,
        runtime_root=tmp_path / "runtime",
    )

    assert command.environment["VLLM_METAL_USE_PAGED_ATTENTION"] == "1"
    assert command.argv[command.argv.index("--max-model-len") + 1] == str(max_model_len)
    assert command.argv[command.argv.index("--max-num-batched-tokens") + 1] == "2048"
    assert "--enable-chunked-prefill" in command.argv
    assert "--enable-prefix-caching" in command.argv
    assert "--enable-prompt-tokens-details" in command.argv
    assert "--no-enable-chunked-prefill" not in command.argv
    assert "--no-enable-prefix-caching" not in command.argv


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("max_model_len", 16384, "context 8192, 32768, 65536, or 131072"),
        ("paged_attention", False, "require paged attention"),
        ("max_new_tokens", 256, "max_new_tokens 1024"),
        ("timeout_s", 601, "pinned timeout"),
        ("max_num_batched_tokens", 4096, "max_num_batched_tokens 2048"),
        ("enable_chunked_prefill", False, "chunked prefill"),
        ("enable_prefix_caching", False, "prefix caching"),
    ],
)
def test_long_context_worker_fails_closed_if_validated_provider_is_tampered(
    tmp_path: Path,
    field: str,
    value: object,
    message: str,
) -> None:
    provider = _provider(
        tmp_path,
        paged_attention=True,
        max_model_len=32768,
    )
    object.__setattr__(provider, field, value)

    with pytest.raises(vllm_metal_worker.WorkerConfigurationError, match=message):
        vllm_metal_worker.build_serve_command(
            provider,
            runtime_root=tmp_path / "runtime",
        )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("paged_attention", True, "legacy GPT 8K"),
        ("enable_chunked_prefill", True, "legacy GPT 8K"),
    ],
)
def test_gpt_8k_worker_preserves_the_nonpaged_unchunked_contract(
    tmp_path: Path,
    field: str,
    value: object,
    message: str,
) -> None:
    provider = _provider(tmp_path)
    object.__setattr__(provider, field, value)

    with pytest.raises(vllm_metal_worker.WorkerConfigurationError, match=message):
        vllm_metal_worker.build_serve_command(
            provider,
            runtime_root=tmp_path / "runtime",
        )


def test_gemma_serve_requires_a_matching_private_template_and_redacts_its_path(
    tmp_path: Path,
) -> None:
    template = tmp_path / "gemma4.jinja"
    template.write_text("{{ messages }}", encoding="utf-8")
    template_fingerprint = f"sha256:{hashlib.sha256(template.read_bytes()).hexdigest()}"
    provider = _provider(
        tmp_path,
        model_id="mlx-community/gemma-4-E2B-it",
        served_model_name="gemma-e2b-m4",
        tool_parser="gemma4",
        reasoning_parser="gemma4",
        template_fingerprint=template_fingerprint,
        paged_attention=True,
        enable_thinking=False,
    )

    with pytest.raises(vllm_metal_worker.WorkerConfigurationError, match="chat template"):
        vllm_metal_worker.build_serve_command(provider, runtime_root=tmp_path / "runtime")

    command = vllm_metal_worker.build_serve_command(
        provider,
        runtime_root=tmp_path / "runtime",
        chat_template=template,
    )

    assert command.argv[-6:] == (
        "--reasoning-parser",
        "gemma4",
        "--chat-template",
        str(template),
        "--default-chat-template-kwargs",
        '{"enable_thinking":false}',
    )
    assert command.environment["VLLM_METAL_USE_PAGED_ATTENTION"] == "1"
    assert str(template) not in command.redacted()
    assert "<chat-template>" in command.redacted()


@pytest.mark.parametrize(
    ("enable_thinking", "rendered"),
    [(False, '{"enable_thinking":false}'), (True, '{"enable_thinking":true}')],
)
def test_gemma_worker_matches_paged_attention_and_thinking_defaults(
    tmp_path: Path,
    enable_thinking: bool,
    rendered: str,
) -> None:
    template = tmp_path / "gemma4.jinja"
    template.write_text("{{ messages }}", encoding="utf-8")
    provider = _provider(
        tmp_path,
        model_id="mlx-community/gemma-4-E2B-it",
        served_model_name="gemma-e2b-m4",
        tool_parser="gemma4",
        reasoning_parser="gemma4",
        template_fingerprint=f"sha256:{hashlib.sha256(template.read_bytes()).hexdigest()}",
        paged_attention=True,
        enable_thinking=enable_thinking,
    )

    command = vllm_metal_worker.build_serve_command(
        provider,
        runtime_root=tmp_path / "runtime",
        chat_template=template,
    )

    index = command.argv.index("--default-chat-template-kwargs")
    assert command.argv[index + 1] == rendered
    assert command.environment["VLLM_METAL_USE_PAGED_ATTENTION"] == "1"


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("max_num_batched_tokens", 4096, "max_num_batched_tokens 2048"),
        ("enable_chunked_prefill", False, "chunked prefill"),
        ("enable_prefix_caching", False, "prefix caching"),
    ],
)
def test_gemma_8k_worker_rejects_tampered_scheduler_or_cache_settings(
    tmp_path: Path,
    field: str,
    value: object,
    message: str,
) -> None:
    template = tmp_path / "gemma4.jinja"
    template.write_text("{{ messages }}", encoding="utf-8")
    provider = _provider(
        tmp_path,
        model_id="mlx-community/gemma-4-E2B-it",
        served_model_name="gemma-e2b-m4",
        tool_parser="gemma4",
        reasoning_parser="gemma4",
        template_fingerprint=f"sha256:{hashlib.sha256(template.read_bytes()).hexdigest()}",
        paged_attention=True,
        enable_thinking=False,
    )
    object.__setattr__(provider, field, value)

    with pytest.raises(vllm_metal_worker.WorkerConfigurationError, match=message):
        vllm_metal_worker.build_serve_command(
            provider,
            runtime_root=tmp_path / "runtime",
            chat_template=template,
        )


@pytest.mark.parametrize("max_model_len", [8192, 32768, 65536, 131072])
def test_gemma_worker_accepts_each_public_context_length_with_paged_attention(
    tmp_path: Path,
    max_model_len: int,
) -> None:
    template = tmp_path / "gemma4.jinja"
    template.write_text("{{ messages }}", encoding="utf-8")
    provider = _provider(
        tmp_path,
        model_id="mlx-community/gemma-4-E2B-it",
        served_model_name="gemma-e2b-m4",
        tool_parser="gemma4",
        reasoning_parser="gemma4",
        template_fingerprint=f"sha256:{hashlib.sha256(template.read_bytes()).hexdigest()}",
        paged_attention=True,
        enable_thinking=False,
        max_model_len=max_model_len,
    )

    command = vllm_metal_worker.build_serve_command(
        provider,
        runtime_root=tmp_path / "runtime",
        chat_template=template,
    )

    assert command.argv[command.argv.index("--max-model-len") + 1] == str(max_model_len)
    assert command.environment["VLLM_METAL_USE_PAGED_ATTENTION"] == "1"
    assert "--enable-chunked-prefill" in command.argv
    assert "--enable-prefix-caching" in command.argv
    assert "--enable-prompt-tokens-details" in command.argv


def test_provision_plan_builds_pinned_sources_without_a_pypi_vllm_core_wheel(
    tmp_path: Path,
) -> None:
    plan = vllm_metal_worker.build_provision_plan(
        runtime_root=tmp_path / "runtime",
        python_executable=Path("/opt/homebrew/bin/python3.12"),
    )

    rendered = "\n".join(command.redacted() for command in plan).replace("'", "")
    assert "vllm-metal==" not in rendered
    assert "git clone --no-checkout https://github.com/vllm-project/vllm-metal.git" in rendered
    assert "git clone --no-checkout https://github.com/vllm-project/vllm.git" in rendered
    assert (
        f"git -C <build-dir>/vllm-metal checkout --detach {vllm_metal_worker.PINNED_RUNTIME.metal_revision}"
        in rendered
    )
    assert (
        f"git -C <build-dir>/vllm checkout --detach {vllm_metal_worker.PINNED_RUNTIME.vllm_revision}"
        in rendered
    )
    assert "uv pip install --python <worker-python> -r requirements/cpu.txt" in rendered
    assert "-r <build-dir>/vllm-metal/pyproject.toml" in rendered
    assert "transformers==5.12.1" in rendered
    assert "uv pip install --python <worker-python> ." in rendered
    metal_install = next(
        command
        for command in plan
        if command.cwd == tmp_path / "runtime" / "build" / "vllm-metal"
        and command.argv[:3] == ("uv", "pip", "install")
    )
    assert metal_install.argv[-1:] == (".",)
    assert "-e" not in metal_install.argv
    build_command = (
        str(tmp_path / "runtime" / "worker-venv" / "bin" / "python"),
        "-m",
        "vllm_metal.metal.build",
    )
    assert build_command in [command.argv for command in plan]
    assert [command.argv for command in plan].index(build_command) < plan.index(metal_install)
    assert "--exclude-newer" not in rendered


def test_fresh_runtime_override_is_scoped_to_the_three_install_commands(
    tmp_path: Path,
) -> None:
    plan = vllm_metal_worker.build_provision_plan(
        runtime_root=tmp_path / "runtime",
        python_executable=Path("/opt/homebrew/bin/python3.12"),
        allow_fresh_pinned_runtime=True,
    )

    install_commands = [command for command in plan if command.argv[:3] == ("uv", "pip", "install")]

    assert len(install_commands) == 3
    assert all(
        (
            "--exclude-newer",
            vllm_metal_worker.FRESH_RELEASE_CUTOFF,
        )
        == command.argv[3:5]
        for command in install_commands
    )
    assert all(
        "--exclude-newer" not in command.argv for command in plan if command not in install_commands
    )


def test_runtime_manifest_is_private_redacted_and_prevents_an_overwrite(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime"

    manifest_path = vllm_metal_worker.write_runtime_manifest(
        runtime_root,
        python_version="3.12.13",
        architecture="arm64",
        pip_check="ok",
        package_versions=_package_versions(),
        dependency_freeze_sha256=DEPENDENCY_DIGEST,
        installed_distributions_sha256=INSTALLED_DIGEST,
        release_age_override_cutoff=vllm_metal_worker.FRESH_RELEASE_CUTOFF,
    )

    assert manifest_path == runtime_root / "runtime" / "worker-runtime.json"
    assert stat.S_IMODE(os.stat(manifest_path.parent).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(manifest_path).st_mode) == 0o600
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert payload == {
        "schema_version": vllm_metal_worker.RUNTIME_MANIFEST_SCHEMA_VERSION,
        "runtime_version": vllm_metal_worker.PINNED_RUNTIME.runtime_version,
        "metal_revision": vllm_metal_worker.PINNED_RUNTIME.metal_revision,
        "vllm_revision": vllm_metal_worker.PINNED_RUNTIME.vllm_revision,
        "python_version": "3.12.13",
        "architecture": "arm64",
        **_package_versions(),
        "pip_check": "ok",
        "dependency_freeze_sha256": DEPENDENCY_DIGEST,
        "installed_distributions_sha256": INSTALLED_DIGEST,
        "release_age_override_cutoff": vllm_metal_worker.FRESH_RELEASE_CUTOFF,
    }
    assert str(runtime_root) not in manifest_path.read_text(encoding="utf-8")

    with pytest.raises(vllm_metal_worker.WorkerProvisionError, match="already exists"):
        vllm_metal_worker.write_runtime_manifest(
            runtime_root,
            python_version="3.12.13",
            architecture="arm64",
            pip_check="ok",
            package_versions=_package_versions(),
            dependency_freeze_sha256=DEPENDENCY_DIGEST,
            installed_distributions_sha256=INSTALLED_DIGEST,
            release_age_override_cutoff=vllm_metal_worker.FRESH_RELEASE_CUTOFF,
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", 1),
        ("vllm_version", "0.25.1"),
        ("dependency_freeze_sha256", "sha256:not-a-digest"),
        ("installed_distributions_sha256", "sha256:not-a-digest"),
        ("release_age_override_cutoff", "2026-07-28T00:00:00Z"),
    ],
)
def test_runtime_manifest_rejects_stale_or_malformed_provenance(
    tmp_path: Path,
    field: str,
    value: object,
) -> None:
    runtime_root = tmp_path / "runtime"
    manifest_path = vllm_metal_worker.write_runtime_manifest(
        runtime_root,
        python_version="3.12.13",
        architecture="arm64",
        pip_check="ok",
        package_versions=_package_versions(),
        dependency_freeze_sha256=DEPENDENCY_DIGEST,
        installed_distributions_sha256=INSTALLED_DIGEST,
        release_age_override_cutoff=vllm_metal_worker.FRESH_RELEASE_CUTOFF,
    )
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload[field] = value
    manifest_path.write_text(json.dumps(payload), encoding="utf-8")
    manifest_path.chmod(0o600)

    with pytest.raises(vllm_metal_worker.WorkerProvisionError, match="pinned runtime"):
        vllm_metal_worker.load_runtime_manifest(runtime_root)


def test_runtime_manifest_rejects_data_beyond_the_bounded_document(
    tmp_path: Path,
) -> None:
    runtime_root = tmp_path / "runtime"
    manifest_path = vllm_metal_worker.write_runtime_manifest(
        runtime_root,
        python_version="3.12.13",
        architecture="arm64",
        pip_check="ok",
        package_versions=_package_versions(),
        dependency_freeze_sha256=DEPENDENCY_DIGEST,
        installed_distributions_sha256=INSTALLED_DIGEST,
        release_age_override_cutoff=vllm_metal_worker.FRESH_RELEASE_CUTOFF,
    )
    payload = manifest_path.read_bytes()
    manifest_path.write_bytes(payload + b" " * (16_384 - len(payload)) + b"x")
    manifest_path.chmod(0o600)

    with pytest.raises(vllm_metal_worker.WorkerProvisionError, match="size limit"):
        vllm_metal_worker.load_runtime_manifest(runtime_root)


def test_dependency_freeze_digest_is_order_and_local_path_independent(tmp_path: Path) -> None:
    worker_python = tmp_path / "worker-python"
    outputs = iter(
        [
            "transformers==5.12.1\n"
            "vllm @ file:///private/first/vllm\n"
            "vllm-metal @ file:///private/first/vllm-metal\n",
            "vllm-metal @ file:///different/root/vllm-metal\n"
            "vllm @ file:///different/root/vllm\n"
            "transformers==5.12.1\n",
            "vllm-metal @ file:///different/root/vllm-metal\n"
            "vllm @ file:///different/root/vllm\n"
            "transformers==5.12.0\n",
        ]
    )

    def run_command(argv, **kwargs):  # noqa: ANN001, ANN202
        del kwargs
        return subprocess.CompletedProcess(argv, 0, stdout=next(outputs), stderr="")

    first = vllm_metal_worker._dependency_freeze_digest(run_command, worker_python)
    second = vllm_metal_worker._dependency_freeze_digest(run_command, worker_python)
    changed = vllm_metal_worker._dependency_freeze_digest(run_command, worker_python)

    assert first == second
    assert changed != first


def test_installed_runtime_probe_rejects_any_package_version_drift() -> None:
    payload = json.loads(_installed_facts_json())
    payload["transformers_version"] = "5.12.0"

    with pytest.raises(vllm_metal_worker.WorkerProvisionError, match="package versions"):
        vllm_metal_worker._installed_runtime_facts(json.dumps(payload))


def test_provision_refuses_an_existing_runtime_manifest_before_running_commands(
    tmp_path: Path,
) -> None:
    runtime_root = tmp_path / "runtime"
    manifest_directory = runtime_root / "runtime"
    manifest_directory.mkdir(parents=True)
    (manifest_directory / "worker-runtime.json").write_text("{}", encoding="utf-8")
    calls: list[tuple[str, ...]] = []

    def run_command(argv, **kwargs):  # noqa: ANN001, ANN202
        del kwargs
        calls.append(tuple(argv))
        raise AssertionError("provision must not execute after the manifest collision")

    with pytest.raises(vllm_metal_worker.WorkerProvisionError, match="already exists"):
        vllm_metal_worker.provision_runtime(
            runtime_root=runtime_root,
            python_executable=Path("/opt/homebrew/bin/python3.12"),
            run_command=run_command,
        )

    assert calls == []


def test_provision_runs_pinned_build_and_records_only_verified_runtime_facts(
    tmp_path: Path,
) -> None:
    runtime_root = tmp_path / "runtime"
    bootstrap_python = Path("/opt/homebrew/bin/python3.12")
    calls: list[tuple[str, ...]] = []

    def run_command(argv, **kwargs):  # noqa: ANN001, ANN202
        del kwargs
        values = tuple(argv)
        calls.append(values)
        stdout = ""
        if values[:2] == ("git", "clone"):
            Path(values[-1]).mkdir(parents=True)
        elif values[-2:] == ("-m", "vllm_metal.metal.build"):
            _write_native_metal_artifacts(runtime_root / "build" / "vllm-metal")
        elif values[-2:] == ("rev-parse", "HEAD"):
            stdout = (
                f"{vllm_metal_worker.PINNED_RUNTIME.metal_revision}\n"
                if values[2].endswith("vllm-metal")
                else f"{vllm_metal_worker.PINNED_RUNTIME.vllm_revision}\n"
            )
        elif values[0] in {
            str(bootstrap_python),
            str(runtime_root / "worker-venv" / "bin" / "python"),
        }:
            if values[0] == str(bootstrap_python):
                stdout = '{"python_version":"3.12.13","architecture":"arm64"}\n'
            elif "files = distribution.files" in values[-1]:
                stdout = f"{INSTALLED_DIGEST}\n"
            else:
                stdout = f"{_installed_facts_json()}\n"
        elif values[:3] == ("uv", "pip", "freeze"):
            stdout = "vllm==0.26.0\nvllm-metal==0.3.0\ntransformers==5.12.1\n"
        return subprocess.CompletedProcess(values, 0, stdout=stdout, stderr="")

    manifest_path = vllm_metal_worker.provision_runtime(
        runtime_root=runtime_root,
        python_executable=bootstrap_python,
        run_command=run_command,
        allow_fresh_pinned_runtime=True,
    )

    assert manifest_path.exists()
    assert ("xcode-select", "-p") in calls
    assert ("xcrun", "-sdk", "macosx", "metal", "--version") in calls
    assert (
        "git",
        "clone",
        "--no-checkout",
        "https://github.com/vllm-project/vllm-metal.git",
        str(runtime_root / "build" / "vllm-metal"),
    ) in calls
    assert (
        "uv",
        "pip",
        "check",
        "--python",
        str(runtime_root / "worker-venv" / "bin" / "python"),
    ) in calls
    assert all("vllm-metal==" not in " ".join(command) for command in calls)
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert payload["release_age_override_cutoff"] == vllm_metal_worker.FRESH_RELEASE_CUTOFF
    assert payload["dependency_freeze_sha256"].startswith("sha256:")
    assert payload["installed_distributions_sha256"] == INSTALLED_DIGEST


def test_native_metal_artifacts_must_exist_before_runtime_is_attested(tmp_path: Path) -> None:
    metal_source = tmp_path / "vllm-metal"
    artifact_directory = metal_source / "vllm_metal" / "metal"
    artifact_directory.mkdir(parents=True)

    with pytest.raises(vllm_metal_worker.WorkerProvisionError, match="native artifacts"):
        vllm_metal_worker._require_native_metal_artifacts(metal_source)

    _write_native_metal_artifacts(metal_source)

    vllm_metal_worker._require_native_metal_artifacts(metal_source)


def test_pinned_source_verification_rejects_tracked_modifications(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime"

    def run_command(argv, **kwargs):  # noqa: ANN001, ANN202
        del kwargs
        values = tuple(argv)
        if values[-2:] == ("rev-parse", "HEAD"):
            revision = (
                vllm_metal_worker.PINNED_RUNTIME.metal_revision
                if values[2].endswith("vllm-metal")
                else vllm_metal_worker.PINNED_RUNTIME.vllm_revision
            )
            return subprocess.CompletedProcess(values, 0, stdout=f"{revision}\n", stderr="")
        dirty = " M vllm_metal/platform.py\n" if values[2].endswith("vllm-metal") else ""
        return subprocess.CompletedProcess(values, 0, stdout=dirty, stderr="")

    with pytest.raises(vllm_metal_worker.WorkerProvisionError, match="tracked modifications"):
        vllm_metal_worker._verify_pinned_sources(run_command, runtime_root)


def test_attest_recovers_only_an_unmanifested_pinned_runtime(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime"
    worker_python = runtime_root / "worker-venv" / "bin" / "python"
    worker_python.parent.mkdir(parents=True)
    metal_source = runtime_root / "build" / "vllm-metal"
    vllm_source = runtime_root / "build" / "vllm"
    metal_source.mkdir(parents=True)
    vllm_source.mkdir(parents=True)
    _write_native_metal_artifacts(metal_source)
    calls: list[tuple[str, ...]] = []

    def run_command(argv, **kwargs):  # noqa: ANN001, ANN202
        del kwargs
        values = tuple(argv)
        calls.append(values)
        if values[-2:] == ("rev-parse", "HEAD"):
            stdout = (
                f"{vllm_metal_worker.PINNED_RUNTIME.metal_revision}\n"
                if values[2].endswith("vllm-metal")
                else f"{vllm_metal_worker.PINNED_RUNTIME.vllm_revision}\n"
            )
        elif values[0] == str(worker_python):
            stdout = (
                f"{INSTALLED_DIGEST}\n"
                if "files = distribution.files" in values[-1]
                else f"{_installed_facts_json()}\n"
            )
        elif values[:3] == ("uv", "pip", "freeze"):
            stdout = "transformers==5.12.1\nvllm-metal==0.3.0\nvllm==0.26.0\n"
        else:
            stdout = ""
        return subprocess.CompletedProcess(values, 0, stdout=stdout, stderr="")

    manifest_path = vllm_metal_worker.attest_runtime(
        runtime_root=runtime_root,
        run_command=run_command,
    )

    assert manifest_path.exists()
    assert ("git", "-C", str(metal_source), "rev-parse", "HEAD") in calls
    assert ("git", "-C", str(vllm_source), "rev-parse", "HEAD") in calls
    assert (
        "uv",
        "pip",
        "check",
        "--python",
        str(worker_python),
    ) in calls

    with pytest.raises(vllm_metal_worker.WorkerProvisionError, match="already exists"):
        vllm_metal_worker.attest_runtime(
            runtime_root=runtime_root,
            run_command=run_command,
        )


def test_attest_refuses_to_create_a_manifest_when_pip_check_fails(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime"
    worker_python = runtime_root / "worker-venv" / "bin" / "python"
    worker_python.parent.mkdir(parents=True)
    metal_source = runtime_root / "build" / "vllm-metal"
    metal_source.mkdir(parents=True)
    (runtime_root / "build" / "vllm").mkdir(parents=True)
    _write_native_metal_artifacts(metal_source)

    def run_command(argv, **kwargs):  # noqa: ANN001, ANN202
        del kwargs
        values = tuple(argv)
        if values[-2:] == ("rev-parse", "HEAD"):
            stdout = (
                f"{vllm_metal_worker.PINNED_RUNTIME.metal_revision}\n"
                if values[2].endswith("vllm-metal")
                else f"{vllm_metal_worker.PINNED_RUNTIME.vllm_revision}\n"
            )
            return subprocess.CompletedProcess(values, 0, stdout=stdout, stderr="")
        if values[-3:] == ("status", "--porcelain=v1", "--untracked-files=no"):
            return subprocess.CompletedProcess(values, 0, stdout="", stderr="")
        if values[0] == str(worker_python):
            return subprocess.CompletedProcess(
                values,
                0,
                stdout=f"{_installed_facts_json()}\n",
                stderr="",
            )
        raise subprocess.CalledProcessError(1, values, stderr="dependency conflict")

    with pytest.raises(
        vllm_metal_worker.WorkerProvisionError,
        match="dependency check failed",
    ):
        vllm_metal_worker.attest_runtime(
            runtime_root=runtime_root,
            run_command=run_command,
        )

    assert not (runtime_root / "runtime" / "worker-runtime.json").exists()


def test_serve_attestation_rejects_dependency_drift(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime"
    worker_python = runtime_root / "worker-venv" / "bin" / "python"
    worker_python.parent.mkdir(parents=True)
    metal_source = runtime_root / "build" / "vllm-metal"
    vllm_source = runtime_root / "build" / "vllm"
    metal_source.mkdir(parents=True)
    vllm_source.mkdir(parents=True)
    _write_native_metal_artifacts(metal_source)

    def freeze_digest(value: str) -> str:
        def run_command(argv, **kwargs):  # noqa: ANN001, ANN202
            del kwargs
            return subprocess.CompletedProcess(argv, 0, stdout=value, stderr="")

        return vllm_metal_worker._dependency_freeze_digest(run_command, worker_python)

    original_freeze = "vllm==0.26.0\nvllm-metal==0.3.0\ntransformers==5.12.1\n"
    vllm_metal_worker.write_runtime_manifest(
        runtime_root,
        python_version="3.12.13",
        architecture="arm64",
        pip_check="ok",
        package_versions=_package_versions(),
        dependency_freeze_sha256=freeze_digest(original_freeze),
        installed_distributions_sha256=INSTALLED_DIGEST,
        release_age_override_cutoff=vllm_metal_worker.FRESH_RELEASE_CUTOFF,
    )

    def run_command(argv, **kwargs):  # noqa: ANN001, ANN202
        del kwargs
        values = tuple(argv)
        if values[-2:] == ("rev-parse", "HEAD"):
            stdout = (
                f"{vllm_metal_worker.PINNED_RUNTIME.metal_revision}\n"
                if values[2].endswith("vllm-metal")
                else f"{vllm_metal_worker.PINNED_RUNTIME.vllm_revision}\n"
            )
        elif values[0] == str(worker_python):
            stdout = f"{_installed_facts_json()}\n"
        elif values[:3] == ("uv", "pip", "freeze"):
            stdout = original_freeze.replace("transformers==5.12.1", "transformers==5.12.0")
        else:
            stdout = ""
        return subprocess.CompletedProcess(values, 0, stdout=stdout, stderr="")

    with pytest.raises(vllm_metal_worker.WorkerProvisionError, match="freeze"):
        vllm_metal_worker.verify_runtime_attestation(
            runtime_root=runtime_root,
            run_command=run_command,
        )


def test_serve_attestation_rejects_installed_distribution_drift(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime"
    worker_python = runtime_root / "worker-venv" / "bin" / "python"
    worker_python.parent.mkdir(parents=True)
    metal_source = runtime_root / "build" / "vllm-metal"
    vllm_source = runtime_root / "build" / "vllm"
    metal_source.mkdir(parents=True)
    vllm_source.mkdir(parents=True)
    _write_native_metal_artifacts(metal_source)
    freeze = "vllm==0.26.0\nvllm-metal==0.3.0\ntransformers==5.12.1\n"

    def digest_freeze() -> str:
        def run_command(argv, **kwargs):  # noqa: ANN001, ANN202
            del kwargs
            return subprocess.CompletedProcess(argv, 0, stdout=freeze, stderr="")

        return vllm_metal_worker._dependency_freeze_digest(run_command, worker_python)

    vllm_metal_worker.write_runtime_manifest(
        runtime_root,
        python_version="3.12.13",
        architecture="arm64",
        pip_check="ok",
        package_versions=_package_versions(),
        dependency_freeze_sha256=digest_freeze(),
        installed_distributions_sha256=INSTALLED_DIGEST,
        release_age_override_cutoff=vllm_metal_worker.FRESH_RELEASE_CUTOFF,
    )

    def run_command(argv, **kwargs):  # noqa: ANN001, ANN202
        del kwargs
        values = tuple(argv)
        if values[-2:] == ("rev-parse", "HEAD"):
            revision = (
                vllm_metal_worker.PINNED_RUNTIME.metal_revision
                if values[2].endswith("vllm-metal")
                else vllm_metal_worker.PINNED_RUNTIME.vllm_revision
            )
            stdout = f"{revision}\n"
        elif values[-3:] == ("status", "--porcelain=v1", "--untracked-files=no"):
            stdout = ""
        elif values[:3] == ("uv", "pip", "freeze"):
            stdout = freeze
        elif values[0] == str(worker_python) and "files = distribution.files" in values[-1]:
            stdout = f"sha256:{'d' * 64}\n"
        elif values[0] == str(worker_python):
            stdout = f"{_installed_facts_json()}\n"
        else:
            stdout = ""
        return subprocess.CompletedProcess(values, 0, stdout=stdout, stderr="")

    with pytest.raises(vllm_metal_worker.WorkerProvisionError, match="installed worker bytes"):
        vllm_metal_worker.verify_runtime_attestation(
            runtime_root=runtime_root,
            run_command=run_command,
        )


def test_subprocess_environment_drops_ambient_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GH_TOKEN", "secret-github-token")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret-aws-key")
    monkeypatch.setenv("PYTHONPATH", "/private/untrusted-python")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    environment = vllm_metal_worker._sanitized_environment({"VLLM_API_KEY": TOKEN})

    assert environment["PATH"] == "/usr/bin:/bin"
    assert environment["PYTHONNOUSERSITE"] == "1"
    assert environment["VLLM_API_KEY"] == TOKEN
    assert "GH_TOKEN" not in environment
    assert "AWS_SECRET_ACCESS_KEY" not in environment
    assert "PYTHONPATH" not in environment


def test_worker_log_redaction_removes_model_template_and_api_key(tmp_path: Path) -> None:
    provider = _provider(tmp_path)
    command = vllm_metal_worker.build_serve_command(
        provider,
        runtime_root=tmp_path / "runtime",
    )
    raw = f"loading {provider.model_path} with key {TOKEN} from /private/worker.toml"

    redacted = vllm_metal_worker.redact_worker_log_line(raw, command)

    assert str(provider.model_path) not in redacted
    assert TOKEN not in redacted
    assert "/private/worker.toml" not in redacted
    assert "<model-artifact>" in redacted
    assert "<api-key>" in redacted
    assert "<absolute-path>" in redacted


def test_run_worker_persists_only_a_private_redacted_log(tmp_path: Path) -> None:
    provider = _provider(tmp_path)
    command = vllm_metal_worker.build_serve_command(
        provider,
        runtime_root=tmp_path / "runtime",
    )
    calls: list[tuple[str, ...]] = []

    class FakeProcess:
        stdout = iter([f"loading {provider.model_path} with key {TOKEN}\n"])

        def wait(self) -> int:
            return 0

    def popen_factory(argv, **kwargs):  # noqa: ANN001, ANN202
        del kwargs
        calls.append(tuple(argv))
        return FakeProcess()

    log_path = vllm_metal_worker.run_worker(
        command,
        runtime_root=tmp_path / "runtime",
        popen_factory=popen_factory,
    )

    assert calls == [command.argv]
    assert stat.S_IMODE(os.stat(log_path.parent).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(log_path).st_mode) == 0o600
    contents = log_path.read_text(encoding="utf-8")
    assert str(provider.model_path) not in contents
    assert TOKEN not in contents
    assert "<model-artifact>" in contents
    assert "<api-key>" in contents


def test_cli_exposes_separate_provision_and_serve_operations() -> None:
    parser = vllm_metal_worker._build_parser()

    provision = parser.parse_args(["provision"])
    fresh_provision = parser.parse_args(["provision", "--allow-fresh-pinned-runtime"])
    attest = parser.parse_args(["attest"])
    serve = parser.parse_args(["serve", "--provider-config", "private/gpt.toml"])

    assert provision.operation == "provision"
    assert provision.allow_fresh_pinned_runtime is False
    assert fresh_provision.allow_fresh_pinned_runtime is True
    assert attest.operation == "attest"
    assert serve.operation == "serve"
    assert serve.provider_config == Path("private/gpt.toml")
    assert serve.chat_template is None


def test_cli_script_help_runs_from_the_repository_root() -> None:
    result = subprocess.run(
        [sys.executable, "tools/vllm_metal_worker.py", "--help"],
        cwd=Path(__file__).parents[1],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert "provision" in result.stdout
    assert "serve" in result.stdout


def test_cli_script_resolves_provision_helper_before_dispatch(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "tools/vllm_metal_worker.py",
            "--runtime-root",
            str(tmp_path / "runtime"),
            "provision",
            "--python",
            sys.executable,
        ],
        cwd=Path(__file__).parents[1],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert "worker requires native arm64 Python 3.12" in result.stderr
    assert "NameError" not in result.stderr
