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


def _provider(
    tmp_path: Path,
    *,
    model_id: str = "openai/gpt-oss-20b",
    served_model_name: str = "gpt-oss-m4",
    tool_parser: str = "openai",
    reasoning_parser: str | None = None,
    template_fingerprint: str = TEMPLATE_FINGERPRINT,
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
        max_model_len=8192,
        max_num_seqs=1,
        gpu_memory_utilization=0.8,
        tool_parser=tool_parser,
        timeout_s=300,
        reasoning_parser=reasoning_parser,
        paged_attention=False,
    )


def _write_native_metal_artifacts(metal_source: Path) -> None:
    artifact_directory = metal_source / "vllm_metal" / "metal"
    artifact_directory.mkdir(parents=True, exist_ok=True)
    (artifact_directory / "_paged_ops.cpython-312-darwin.so").write_bytes(b"native")
    (artifact_directory / "paged_ops.metallib").write_bytes(b"shader")


def test_pinned_source_lock_has_immutable_revisions_and_a_truthful_runtime_label() -> None:
    runtime = vllm_metal_worker.PINNED_RUNTIME

    assert runtime.metal_tag == "v0.3.0.dev20260720073658"
    assert runtime.metal_revision == "12ee1691958b27aeb387ab6a4bfa81977e52976a"
    assert runtime.vllm_tag == "v0.25.1"
    assert runtime.vllm_revision == "752a3a504485790a2e8491cacbb35c137339ad34"
    assert runtime.runtime_version == ("vllm-metal-source-12ee1691958b+vllm-source-752a3a504485")
    assert vllm_metal_worker.DEFAULT_RUNTIME_ROOT.name == (
        "vllm-metal-v0.3.0.dev20260720073658-vllm-v0.25.1"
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
        "--api-key",
        TOKEN,
        "--max-model-len",
        "8192",
        "--max-num-seqs",
        "1",
        "--gpu-memory-utilization",
        "0.8",
        "--enable-auto-tool-choice",
        "--tool-call-parser",
        "openai",
    )
    assert command.environment == {
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "VLLM_METAL_USE_PAGED_ATTENTION": "0",
    }
    rendered = command.redacted()
    assert TOKEN not in rendered
    assert str(provider.model_path) not in rendered
    assert "<api-key>" in rendered
    assert "<model-artifact>" in rendered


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
    )

    with pytest.raises(vllm_metal_worker.WorkerConfigurationError, match="chat template"):
        vllm_metal_worker.build_serve_command(provider, runtime_root=tmp_path / "runtime")

    command = vllm_metal_worker.build_serve_command(
        provider,
        runtime_root=tmp_path / "runtime",
        chat_template=template,
    )

    assert command.argv[-4:] == ("--reasoning-parser", "gemma4", "--chat-template", str(template))
    assert str(template) not in command.redacted()
    assert "<chat-template>" in command.redacted()


def test_gemma_3k_qualification_command_enables_only_the_approved_geometry(
    tmp_path: Path,
) -> None:
    template = tmp_path / "gemma4.jinja"
    template.write_text("{{ messages }}", encoding="utf-8")
    template_fingerprint = f"sha256:{hashlib.sha256(template.read_bytes()).hexdigest()}"
    provider = _provider(
        tmp_path,
        model_id="mlx-community/gemma-4-e2b-it-4bit",
        served_model_name="gemma-e2b-m4",
        tool_parser="gemma4",
        reasoning_parser="gemma4",
        template_fingerprint=template_fingerprint,
    )
    qualified = VllmProviderConfig(
        **{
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
                "max_num_seqs",
                "tool_parser",
                "timeout_s",
                "reasoning_parser",
                "paged_attention",
            )
        },
        max_model_len=3072,
        gpu_memory_utilization=0.8,
        qualification_profile="gemma-e2b-3072-nonpaged",
    )

    command = vllm_metal_worker.build_serve_command(
        qualified,
        runtime_root=tmp_path / "runtime",
        chat_template=template,
    )

    assert "3072" in command.argv
    assert command.environment["VLLM_METAL_USE_PAGED_ATTENTION"] == "0"


@pytest.mark.parametrize(
    ("qualification_profile", "memory_utilization", "paged_attention", "paged_environment"),
    [
        ("gemma-e2b-8192-mem082-nonpaged", 0.82, False, "0"),
        ("gemma-e2b-8192-paged", 0.8, True, "1"),
    ],
)
def test_gemma_8k_qualification_commands_preserve_the_isolated_trial_geometry(
    tmp_path: Path,
    qualification_profile: str,
    memory_utilization: float,
    paged_attention: bool,
    paged_environment: str,
) -> None:
    template = tmp_path / "gemma4.jinja"
    template.write_text("{{ messages }}", encoding="utf-8")
    template_fingerprint = f"sha256:{hashlib.sha256(template.read_bytes()).hexdigest()}"
    provider = _provider(
        tmp_path,
        model_id="mlx-community/gemma-4-e2b-it-4bit",
        served_model_name="gemma-e2b-m4",
        tool_parser="gemma4",
        reasoning_parser="gemma4",
        template_fingerprint=template_fingerprint,
    )
    qualified = VllmProviderConfig(
        **{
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
                "tool_parser",
                "timeout_s",
                "reasoning_parser",
            )
        },
        gpu_memory_utilization=memory_utilization,
        paged_attention=paged_attention,
        qualification_profile=qualification_profile,
    )

    command = vllm_metal_worker.build_serve_command(
        qualified,
        runtime_root=tmp_path / "runtime",
        chat_template=template,
    )

    assert "8192" in command.argv
    assert str(memory_utilization) in command.argv
    assert command.environment["VLLM_METAL_USE_PAGED_ATTENTION"] == paged_environment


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
    assert "uv pip install --python <worker-python> ." in rendered
    metal_install = next(
        command for command in plan if command.cwd == tmp_path / "runtime" / "build" / "vllm-metal"
    )
    assert metal_install.argv[-2:] == ("-e", ".")
    assert (
        str(tmp_path / "runtime" / "worker-venv" / "bin" / "python"),
        "-m",
        "vllm_metal.metal.build",
    ) in [command.argv for command in plan]
    assert "--exclude-newer" not in rendered


def test_runtime_manifest_is_private_redacted_and_prevents_an_overwrite(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime"

    manifest_path = vllm_metal_worker.write_runtime_manifest(
        runtime_root,
        python_version="3.12.13",
        architecture="arm64",
        pip_check="ok",
    )

    assert manifest_path == runtime_root / "runtime" / "worker-runtime.json"
    assert stat.S_IMODE(os.stat(manifest_path.parent).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(manifest_path).st_mode) == 0o600
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert payload == {
        "schema_version": 1,
        "runtime_version": vllm_metal_worker.PINNED_RUNTIME.runtime_version,
        "metal_revision": vllm_metal_worker.PINNED_RUNTIME.metal_revision,
        "vllm_revision": vllm_metal_worker.PINNED_RUNTIME.vllm_revision,
        "python_version": "3.12.13",
        "architecture": "arm64",
        "pip_check": "ok",
    }
    assert str(runtime_root) not in manifest_path.read_text(encoding="utf-8")

    with pytest.raises(vllm_metal_worker.WorkerProvisionError, match="already exists"):
        vllm_metal_worker.write_runtime_manifest(
            runtime_root,
            python_version="3.12.13",
            architecture="arm64",
            pip_check="ok",
        )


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
            stdout = '{"python_version":"3.12.13","architecture":"arm64"}\n'
        return subprocess.CompletedProcess(values, 0, stdout=stdout, stderr="")

    manifest_path = vllm_metal_worker.provision_runtime(
        runtime_root=runtime_root,
        python_executable=bootstrap_python,
        run_command=run_command,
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


def test_native_metal_artifacts_must_exist_before_runtime_is_attested(tmp_path: Path) -> None:
    metal_source = tmp_path / "vllm-metal"
    artifact_directory = metal_source / "vllm_metal" / "metal"
    artifact_directory.mkdir(parents=True)

    with pytest.raises(vllm_metal_worker.WorkerProvisionError, match="native artifacts"):
        vllm_metal_worker._require_native_metal_artifacts(metal_source)

    _write_native_metal_artifacts(metal_source)

    vllm_metal_worker._require_native_metal_artifacts(metal_source)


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
            stdout = '{"python_version":"3.12.13","architecture":"arm64"}\n'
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
        if values[0] == str(worker_python):
            return subprocess.CompletedProcess(
                values,
                0,
                stdout='{"python_version":"3.12.13","architecture":"arm64"}\n',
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
    attest = parser.parse_args(["attest"])
    serve = parser.parse_args(["serve", "--provider-config", "private/gpt.toml"])

    assert provision.operation == "provision"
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
