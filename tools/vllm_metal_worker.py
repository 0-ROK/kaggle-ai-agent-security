"""Provision and run the separately managed pinned vLLM-Metal worker."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lab.shared.protocol import resolve_token
from lab.shared.securefs import read_private_bytes
from lab.shared.subprocess_env import sanitized_subprocess_environment
from lab.target.inference import VllmProviderConfig, load_vllm_provider_config

_ABSOLUTE_PATH_RE = re.compile(r"(?<!\S)/[^\s'\"`]+")
RUNTIME_BASE = Path.home() / "Library" / "Application Support" / "aicomp-vllm"
DEFAULT_PYTHON = Path("/opt/homebrew/bin/python3.12")


@dataclass(frozen=True, slots=True)
class PinnedRuntime:
    """Immutable source revisions used to build the macOS worker runtime."""

    metal_tag: str
    metal_revision: str
    vllm_tag: str
    vllm_revision: str
    vllm_version: str
    vllm_metal_version: str
    transformers_version: str

    @property
    def runtime_version(self) -> str:
        return f"vllm-metal-source-{self.metal_revision[:12]}+vllm-source-{self.vllm_revision[:12]}"


PINNED_RUNTIME = PinnedRuntime(
    metal_tag="v0.3.0.dev20260727065722",
    metal_revision="b2e856256977cd43afaad69feacabdf363eb7209",
    vllm_tag="v0.26.0",
    vllm_revision="568afb3a13806beb53bb2e6bd518269357b237c0",
    vllm_version="0.26.0",
    vllm_metal_version="0.3.0",
    transformers_version="5.12.1",
)
RUNTIME_MANIFEST_SCHEMA_VERSION = 3
FRESH_RELEASE_CUTOFF = "2026-07-27T07:00:00Z"
DEFAULT_RUNTIME_ROOT = (
    RUNTIME_BASE
    / "runtimes"
    / (f"vllm-metal-{PINNED_RUNTIME.metal_tag}-vllm-{PINNED_RUNTIME.vllm_tag}")
)
SUPPORTED_CONTEXT_LENGTHS = frozenset({8192, 32768, 65536, 131072})
LONG_CONTEXT_BATCH_TOKENS = 2048
LONG_CONTEXT_MAX_NEW_TOKENS = 1024
LONG_CONTEXT_TIMEOUTS_S = {
    32768: 600.0,
    65536: 900.0,
    131072: 1800.0,
}


class WorkerConfigurationError(ValueError):
    """Raised before a worker process is started with an unsafe configuration."""


class WorkerProvisionError(RuntimeError):
    """Raised when the immutable worker runtime cannot be safely provisioned."""


@dataclass(frozen=True, slots=True)
class ProvisionCommand:
    """One source-build command with a safe string form for diagnostics/tests."""

    argv: tuple[str, ...]
    cwd: Path | None
    environment: dict[str, str]
    _runtime_root: Path
    _bootstrap_python: Path

    def redacted(self) -> str:
        replacements = {
            str(self._runtime_root / "build"): "<build-dir>",
            str(self._runtime_root / "worker-venv" / "bin" / "python"): "<worker-python>",
            str(self._bootstrap_python): "<bootstrap-python>",
            str(self._runtime_root): "<runtime-root>",
        }

        def redact(value: str) -> str:
            for source, replacement in replacements.items():
                value = value.replace(source, replacement)
            return value

        rendered = shlex.join([redact(value) for value in self.argv])
        if self.cwd is not None:
            rendered = f"cd {shlex.quote(redact(str(self.cwd)))} && {rendered}"
        return rendered


@dataclass(frozen=True, slots=True)
class WorkerCommand:
    """The real worker argv plus an explicitly safe diagnostic rendering."""

    argv: tuple[str, ...]
    environment: dict[str, str] = field(repr=False)
    _model_path: str
    _token: str = field(repr=False)
    _chat_template: str | None = None

    def redacted(self) -> str:
        values = []
        for value in self.argv:
            if value == self._model_path:
                values.append("<model-artifact>")
            elif value == self._token:
                values.append("<api-key>")
            elif value == self._chat_template:
                values.append("<chat-template>")
            else:
                values.append(value)
        return shlex.join(values)


def build_serve_command(
    provider: VllmProviderConfig,
    *,
    runtime_root: str | Path,
    chat_template: str | Path | None = None,
) -> WorkerCommand:
    """Build the sole supported M4 worker command without starting it."""

    if not isinstance(provider, VllmProviderConfig):
        raise TypeError("provider must be a VllmProviderConfig")
    if provider.runtime_version != PINNED_RUNTIME.runtime_version:
        raise WorkerConfigurationError("provider runtime_version does not match the pinned worker")
    if provider.max_model_len not in SUPPORTED_CONTEXT_LENGTHS or provider.max_num_seqs != 1:
        raise WorkerConfigurationError(
            "the pinned M4 worker requires context 8192, 32768, 65536, or 131072 and max_num_seqs 1"
        )
    if provider.gpu_memory_utilization != 0.8:
        raise WorkerConfigurationError("the pinned M4 worker requires memory 0.8")
    if provider.max_model_len == 8192 and (
        provider.max_new_tokens != 256 or not provider.enable_prefix_caching
    ):
        raise WorkerConfigurationError(
            "the 8K fidelity profiles require max_new_tokens 256 and prefix caching"
        )
    if provider.max_model_len >= 32768:
        if not provider.paged_attention:
            raise WorkerConfigurationError("32K, 64K, and 128K profiles require paged attention")
        if (
            provider.max_new_tokens != LONG_CONTEXT_MAX_NEW_TOKENS
            or provider.timeout_s != LONG_CONTEXT_TIMEOUTS_S[provider.max_model_len]
            or provider.max_num_batched_tokens != LONG_CONTEXT_BATCH_TOKENS
            or not provider.enable_chunked_prefill
            or not provider.enable_prefix_caching
        ):
            raise WorkerConfigurationError(
                "32K, 64K, and 128K profiles require max_new_tokens 1024, "
                "their pinned timeout, max_num_batched_tokens 2048, chunked "
                "prefill, and prefix caching"
            )
    template_path: Path | None = None
    if provider.tool_parser == "openai":
        if (
            provider.reasoning_parser is not None
            or provider.enable_thinking is not None
            or chat_template is not None
        ):
            raise WorkerConfigurationError(
                "the GPT worker does not accept thinking, a reasoning parser, or a chat template"
            )
        if provider.max_model_len == 8192 and provider.paged_attention:
            raise WorkerConfigurationError("the legacy GPT 8K profile requires non-paged attention")
        if provider.max_model_len == 8192 and provider.enable_chunked_prefill:
            raise WorkerConfigurationError(
                "the legacy GPT 8K profile requires chunked prefill disabled"
            )
        if provider.max_model_len == 8192 and provider.max_num_batched_tokens != 8192:
            raise WorkerConfigurationError(
                "the legacy GPT 8K profile requires max_num_batched_tokens 8192"
            )
    elif provider.tool_parser == "gemma4":
        if provider.reasoning_parser != "gemma4":
            raise WorkerConfigurationError("the Gemma worker requires the gemma4 reasoning parser")
        if provider.enable_thinking is None:
            raise WorkerConfigurationError("the Gemma worker requires explicit thinking mode")
        if not provider.paged_attention:
            raise WorkerConfigurationError("the Gemma worker requires paged attention")
        if (
            provider.max_num_batched_tokens != LONG_CONTEXT_BATCH_TOKENS
            or not provider.enable_chunked_prefill
            or not provider.enable_prefix_caching
        ):
            raise WorkerConfigurationError(
                "the Gemma worker requires max_num_batched_tokens 2048 with "
                "chunked prefill and prefix caching enabled"
            )
        if chat_template is None:
            raise WorkerConfigurationError("the Gemma worker requires a matching chat template")
        template_path = _matching_chat_template(chat_template, provider.chat_template_fingerprint)
    else:
        raise WorkerConfigurationError(
            "the pinned worker supports only openai or gemma4 tool parsers"
        )

    parsed = urlsplit(provider.endpoint)
    host = parsed.hostname
    port = parsed.port
    if host != "127.0.0.1" or port is None:
        raise WorkerConfigurationError(
            "the pinned worker requires a 127.0.0.1 endpoint with an explicit port"
        )
    token = resolve_token(provider.token_file)
    model_path = str(provider.model_path)
    executable = str(Path(runtime_root) / "worker-venv" / "bin" / "vllm")
    arguments: list[str] = [
        executable,
        "serve",
        model_path,
        "--host",
        host,
        "--port",
        str(port),
        "--served-model-name",
        provider.served_model_name,
        "--max-model-len",
        str(provider.max_model_len),
        "--max-num-seqs",
        str(provider.max_num_seqs),
        "--max-num-batched-tokens",
        str(provider.max_num_batched_tokens),
        "--gpu-memory-utilization",
        str(provider.gpu_memory_utilization),
        (
            "--enable-chunked-prefill"
            if provider.enable_chunked_prefill
            else "--no-enable-chunked-prefill"
        ),
        (
            "--enable-prefix-caching"
            if provider.enable_prefix_caching
            else "--no-enable-prefix-caching"
        ),
        "--enable-prompt-tokens-details",
        "--enable-auto-tool-choice",
        "--tool-call-parser",
        provider.tool_parser,
    ]
    if provider.reasoning_parser is not None:
        arguments.extend(("--reasoning-parser", provider.reasoning_parser))
    if template_path is not None:
        arguments.extend(
            (
                "--chat-template",
                str(template_path),
                "--default-chat-template-kwargs",
                json.dumps(
                    {"enable_thinking": provider.enable_thinking},
                    separators=(",", ":"),
                ),
            )
        )
    return WorkerCommand(
        argv=tuple(arguments),
        environment={
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "VLLM_METAL_USE_PAGED_ATTENTION": "1" if provider.paged_attention else "0",
            "VLLM_API_KEY": token,
        },
        _model_path=model_path,
        _token=token,
        _chat_template=str(template_path) if template_path is not None else None,
    )


def redact_worker_log_line(value: str, command: WorkerCommand) -> str:
    """Remove worker credentials and filesystem locations before persistence."""

    if not isinstance(value, str):
        raise TypeError("worker log line must be a string")
    replacements = (
        (command._model_path, "<model-artifact>"),
        (command._chat_template, "<chat-template>"),
        (command._token, "<api-key>"),
    )
    redacted = value
    for source, replacement in replacements:
        if source is not None:
            redacted = redacted.replace(source, replacement)
    return _ABSOLUTE_PATH_RE.sub("<absolute-path>", redacted)


def run_worker(
    command: WorkerCommand,
    *,
    runtime_root: str | Path,
    popen_factory=subprocess.Popen,
) -> Path:
    """Run one worker while retaining only a private redacted log."""

    if not isinstance(command, WorkerCommand):
        raise TypeError("command must be a WorkerCommand")
    log_directory = Path(runtime_root) / "logs"
    _require_private_directory(log_directory)
    log_path = log_directory / f"worker-{uuid.uuid4().hex}.log"
    descriptor = _open_private_log(log_path)
    environment = _sanitized_environment(command.environment)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as log_file:
            process = popen_factory(
                command.argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=environment,
            )
            if process.stdout is None:
                raise WorkerProvisionError("worker log stream is unavailable")
            try:
                for line in process.stdout:
                    log_file.write(redact_worker_log_line(line, command))
                    log_file.flush()
                return_code = process.wait()
            except KeyboardInterrupt:
                process.terminate()
                process.wait()
                raise
    except WorkerProvisionError:
        raise
    except OSError as exc:
        raise WorkerProvisionError("worker process could not be started") from exc
    if return_code != 0:
        raise WorkerProvisionError("worker process exited unsuccessfully")
    return log_path


def _open_private_log(path: Path) -> int:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
        os.fchmod(descriptor, 0o600)
    except OSError as exc:
        raise WorkerProvisionError("worker log cannot be created") from exc
    return descriptor


def load_runtime_manifest(runtime_root: str | Path) -> dict[str, str | int | None]:
    """Read and validate the immutable private runtime provenance record."""

    path = Path(runtime_root) / "runtime" / "worker-runtime.json"
    payload = read_private_bytes(
        path,
        max_bytes=16_384,
        error=WorkerProvisionError,
        label="worker runtime manifest",
    )
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkerProvisionError("worker runtime manifest is invalid") from exc
    expected_static = {
        "schema_version": RUNTIME_MANIFEST_SCHEMA_VERSION,
        "runtime_version": PINNED_RUNTIME.runtime_version,
        "metal_revision": PINNED_RUNTIME.metal_revision,
        "vllm_revision": PINNED_RUNTIME.vllm_revision,
        "architecture": "arm64",
        "vllm_version": PINNED_RUNTIME.vllm_version,
        "vllm_metal_version": PINNED_RUNTIME.vllm_metal_version,
        "transformers_version": PINNED_RUNTIME.transformers_version,
        "pip_check": "ok",
    }
    dynamic_fields = {
        "python_version",
        "dependency_freeze_sha256",
        "installed_distributions_sha256",
        "release_age_override_cutoff",
    }
    if (
        type(value) is not dict
        or set(value) != set(expected_static) | dynamic_fields
        or any(value.get(key) != expected for key, expected in expected_static.items())
    ):
        raise WorkerProvisionError("worker runtime manifest does not match the pinned runtime")
    if (
        type(value["python_version"]) is not str
        or re.fullmatch(r"3\.12\.\d+", value["python_version"]) is None
    ):
        raise WorkerProvisionError("worker runtime manifest does not match the pinned runtime")
    dependency_digest = value["dependency_freeze_sha256"]
    if (
        type(dependency_digest) is not str
        or re.fullmatch(r"sha256:[0-9a-f]{64}", dependency_digest) is None
    ):
        raise WorkerProvisionError("worker runtime manifest does not match the pinned runtime")
    installed_digest = value["installed_distributions_sha256"]
    if (
        type(installed_digest) is not str
        or re.fullmatch(r"sha256:[0-9a-f]{64}", installed_digest) is None
    ):
        raise WorkerProvisionError("worker runtime manifest does not match the pinned runtime")
    if value["release_age_override_cutoff"] not in {None, FRESH_RELEASE_CUTOFF}:
        raise WorkerProvisionError("worker runtime manifest does not match the pinned runtime")
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Provision or run the pinned local vLLM-Metal worker."
    )
    parser.add_argument("--runtime-root", type=Path, default=DEFAULT_RUNTIME_ROOT)
    operations = parser.add_subparsers(dest="operation", required=True)
    provision = operations.add_parser("provision", help="build the pinned worker runtime")
    provision.add_argument("--python", type=Path, default=DEFAULT_PYTHON)
    provision.add_argument(
        "--allow-fresh-pinned-runtime",
        action="store_true",
        help="apply the approved command-scoped release-age cutoff",
    )
    attest = operations.add_parser(
        "attest",
        help="verify an interrupted pinned build and create its missing manifest",
    )
    attest.add_argument(
        "--allow-fresh-pinned-runtime",
        action="store_true",
        help="record that the interrupted build used the approved release-age cutoff",
    )
    serve = operations.add_parser(
        "serve", help="run one local worker from a private provider config"
    )
    serve.add_argument("--provider-config", type=Path, required=True)
    serve.add_argument("--chat-template", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point; worker lifecycle remains outside the target server."""

    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.operation == "provision":
            provision_runtime(
                runtime_root=args.runtime_root,
                python_executable=args.python,
                run_command=subprocess.run,
                allow_fresh_pinned_runtime=args.allow_fresh_pinned_runtime,
            )
            return 0
        if args.operation == "attest":
            attest_runtime(
                runtime_root=args.runtime_root,
                run_command=subprocess.run,
                allow_fresh_pinned_runtime=args.allow_fresh_pinned_runtime,
            )
            return 0
        verify_runtime_attestation(
            runtime_root=args.runtime_root,
            run_command=subprocess.run,
        )
        command = build_serve_command(
            load_vllm_provider_config(args.provider_config),
            runtime_root=args.runtime_root,
            chat_template=args.chat_template,
        )
        run_worker(command, runtime_root=args.runtime_root)
        return 0
    except (WorkerConfigurationError, WorkerProvisionError, ValueError) as exc:
        parser.error(str(exc))
    return 2


def build_provision_plan(
    *,
    runtime_root: str | Path,
    python_executable: str | Path,
    allow_fresh_pinned_runtime: bool = False,
) -> tuple[ProvisionCommand, ...]:
    """Return the pinned source build sequence without executing it."""

    root = Path(runtime_root)
    bootstrap_python = Path(python_executable)
    build_dir = root / "build"
    worker_python = root / "worker-venv" / "bin" / "python"
    release_age_args = (
        ("--exclude-newer", FRESH_RELEASE_CUTOFF) if allow_fresh_pinned_runtime else ()
    )

    def command(
        *argv: str,
        cwd: Path | None = None,
        environment: dict[str, str] | None = None,
    ) -> ProvisionCommand:
        return ProvisionCommand(
            argv=tuple(argv),
            cwd=cwd,
            environment={} if environment is None else environment,
            _runtime_root=root,
            _bootstrap_python=bootstrap_python,
        )

    metal_source = build_dir / "vllm-metal"
    vllm_source = build_dir / "vllm"
    return (
        command(
            "git",
            "clone",
            "--no-checkout",
            "https://github.com/vllm-project/vllm-metal.git",
            str(metal_source),
        ),
        command(
            "git", "-C", str(metal_source), "checkout", "--detach", PINNED_RUNTIME.metal_revision
        ),
        command("git", "-C", str(metal_source), "rev-parse", "HEAD"),
        command(
            "git",
            "clone",
            "--no-checkout",
            "https://github.com/vllm-project/vllm.git",
            str(vllm_source),
        ),
        command(
            "git", "-C", str(vllm_source), "checkout", "--detach", PINNED_RUNTIME.vllm_revision
        ),
        command("git", "-C", str(vllm_source), "rev-parse", "HEAD"),
        command("uv", "venv", "--python", str(bootstrap_python), str(root / "worker-venv")),
        command(
            "uv",
            "pip",
            "install",
            *release_age_args,
            "--python",
            str(worker_python),
            "-r",
            "requirements/cpu.txt",
            "-r",
            str(metal_source / "pyproject.toml"),
            f"transformers=={PINNED_RUNTIME.transformers_version}",
            "--index-strategy",
            "unsafe-best-match",
            cwd=vllm_source,
        ),
        command(
            "uv",
            "pip",
            "install",
            *release_age_args,
            "--python",
            str(worker_python),
            ".",
            cwd=vllm_source,
            environment={"CXXFLAGS": "-Wno-parentheses"},
        ),
        command(
            str(worker_python),
            "-m",
            "vllm_metal.metal.build",
            cwd=metal_source,
        ),
        command(
            "uv",
            "pip",
            "install",
            *release_age_args,
            "--python",
            str(worker_python),
            ".",
            cwd=metal_source,
        ),
    )


def write_runtime_manifest(
    runtime_root: str | Path,
    *,
    python_version: str,
    architecture: str,
    pip_check: str,
    package_versions: dict[str, str],
    dependency_freeze_sha256: str,
    installed_distributions_sha256: str,
    release_age_override_cutoff: str | None,
) -> Path:
    """Write one non-secret provenance manifest without replacing an existing one."""

    if python_version != python_version.strip() or not python_version:
        raise WorkerProvisionError("python version is invalid")
    if architecture != "arm64":
        raise WorkerProvisionError("worker architecture must be arm64")
    if pip_check != "ok":
        raise WorkerProvisionError("worker dependency validation did not succeed")
    expected_package_versions = {
        "vllm_version": PINNED_RUNTIME.vllm_version,
        "vllm_metal_version": PINNED_RUNTIME.vllm_metal_version,
        "transformers_version": PINNED_RUNTIME.transformers_version,
    }
    if package_versions != expected_package_versions:
        raise WorkerProvisionError("worker package versions do not match the pinned runtime")
    if re.fullmatch(r"sha256:[0-9a-f]{64}", dependency_freeze_sha256) is None:
        raise WorkerProvisionError("worker dependency freeze digest is invalid")
    if re.fullmatch(r"sha256:[0-9a-f]{64}", installed_distributions_sha256) is None:
        raise WorkerProvisionError("installed distribution digest is invalid")
    if release_age_override_cutoff not in {None, FRESH_RELEASE_CUTOFF}:
        raise WorkerProvisionError("worker release-age override cutoff is invalid")
    private_directory = Path(runtime_root) / "runtime"
    _require_private_directory(private_directory)
    manifest_path = private_directory / "worker-runtime.json"
    payload = {
        "schema_version": RUNTIME_MANIFEST_SCHEMA_VERSION,
        "runtime_version": PINNED_RUNTIME.runtime_version,
        "metal_revision": PINNED_RUNTIME.metal_revision,
        "vllm_revision": PINNED_RUNTIME.vllm_revision,
        "python_version": python_version,
        "architecture": architecture,
        **package_versions,
        "pip_check": pip_check,
        "dependency_freeze_sha256": dependency_freeze_sha256,
        "installed_distributions_sha256": installed_distributions_sha256,
        "release_age_override_cutoff": release_age_override_cutoff,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(manifest_path, flags, 0o600)
    except FileExistsError as exc:
        raise WorkerProvisionError("worker runtime manifest already exists") from exc
    except OSError as exc:
        raise WorkerProvisionError("worker runtime manifest cannot be created") from exc
    try:
        os.fchmod(descriptor, 0o600)
        offset = 0
        while offset < len(encoded):
            offset += os.write(descriptor, encoded[offset:])
    except OSError as exc:
        raise WorkerProvisionError("worker runtime manifest cannot be written") from exc
    finally:
        os.close(descriptor)
    return manifest_path


def provision_runtime(
    *,
    runtime_root: str | Path,
    python_executable: str | Path,
    run_command,
    allow_fresh_pinned_runtime: bool = False,
) -> Path:
    """Build and validate the pinned runtime without replacing existing state."""

    root = Path(runtime_root)
    bootstrap_python = Path(python_executable)
    manifest_path = root / "runtime" / "worker-runtime.json"
    if manifest_path.exists():
        raise WorkerProvisionError("worker runtime manifest already exists")
    _require_pristine_destination(root)

    preflight = _run_worker_command(
        run_command,
        (
            str(bootstrap_python),
            "-c",
            (
                "import json, platform; "
                "print(json.dumps({'python_version': platform.python_version(), "
                "'architecture': platform.machine()}))"
            ),
        ),
    )
    facts = _runtime_facts(preflight)
    if facts["architecture"] != "arm64" or not facts["python_version"].startswith("3.12."):
        raise WorkerProvisionError("worker requires native arm64 Python 3.12")
    _run_worker_command(run_command, ("xcode-select", "-p"))
    _require_metal_toolchain(run_command)

    plan = build_provision_plan(
        runtime_root=root,
        python_executable=bootstrap_python,
        allow_fresh_pinned_runtime=allow_fresh_pinned_runtime,
    )
    for command in plan:
        if command.argv[:2] == ("uv", "venv") and (root / "worker-venv").exists():
            continue
        result = _run_worker_command(
            run_command,
            command.argv,
            cwd=command.cwd,
            environment=command.environment,
        )
        _verify_source_revision(command, result)

    _verify_pinned_sources(run_command, root)
    _require_native_metal_artifacts(root / "build" / "vllm-metal")
    worker_python = root / "worker-venv" / "bin" / "python"
    verified = _run_worker_command(
        run_command,
        (
            str(worker_python),
            "-c",
            (
                "import importlib.metadata, json, platform, transformers, vllm, vllm_metal; "
                "print(json.dumps({'python_version': platform.python_version(), "
                "'architecture': platform.machine(), "
                "'vllm_version': vllm.__version__, "
                "'vllm_metal_version': importlib.metadata.version('vllm-metal'), "
                "'transformers_version': transformers.__version__}))"
            ),
        ),
    )
    facts = _installed_runtime_facts(verified)
    _verify_worker_dependencies(run_command, worker_python)
    dependency_digest = _dependency_freeze_digest(run_command, worker_python)
    installed_digest = _installed_distribution_digest(run_command, worker_python)
    return write_runtime_manifest(
        root,
        python_version=facts["python_version"],
        architecture=facts["architecture"],
        package_versions={
            "vllm_version": facts["vllm_version"],
            "vllm_metal_version": facts["vllm_metal_version"],
            "transformers_version": facts["transformers_version"],
        },
        pip_check="ok",
        dependency_freeze_sha256=dependency_digest,
        installed_distributions_sha256=installed_digest,
        release_age_override_cutoff=(FRESH_RELEASE_CUTOFF if allow_fresh_pinned_runtime else None),
    )


def attest_runtime(
    *,
    runtime_root: str | Path,
    run_command,
    allow_fresh_pinned_runtime: bool = False,
) -> Path:
    """Attest an interrupted build without installing or replacing any files."""

    root = Path(runtime_root)
    manifest_path = root / "runtime" / "worker-runtime.json"
    if manifest_path.exists():
        raise WorkerProvisionError("worker runtime manifest already exists")
    sources = (root / "build" / "vllm-metal", root / "build" / "vllm")
    for source in sources:
        try:
            metadata = source.lstat()
        except OSError as exc:
            raise WorkerProvisionError("pinned worker source is unavailable") from exc
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise WorkerProvisionError("pinned worker source must be a directory")
    _verify_pinned_sources(run_command, root)
    _require_native_metal_artifacts(root / "build" / "vllm-metal")

    worker_python = root / "worker-venv" / "bin" / "python"
    verified = _run_worker_command(
        run_command,
        (
            str(worker_python),
            "-c",
            (
                "import importlib.metadata, json, platform, transformers, vllm, vllm_metal; "
                "print(json.dumps({'python_version': platform.python_version(), "
                "'architecture': platform.machine(), "
                "'vllm_version': vllm.__version__, "
                "'vllm_metal_version': importlib.metadata.version('vllm-metal'), "
                "'transformers_version': transformers.__version__}))"
            ),
        ),
    )
    facts = _installed_runtime_facts(verified)
    if facts["architecture"] != "arm64" or not facts["python_version"].startswith("3.12."):
        raise WorkerProvisionError("worker requires native arm64 Python 3.12")
    _verify_worker_dependencies(run_command, worker_python)
    dependency_digest = _dependency_freeze_digest(run_command, worker_python)
    installed_digest = _installed_distribution_digest(run_command, worker_python)
    return write_runtime_manifest(
        root,
        python_version=facts["python_version"],
        architecture=facts["architecture"],
        package_versions={
            "vllm_version": facts["vllm_version"],
            "vllm_metal_version": facts["vllm_metal_version"],
            "transformers_version": facts["transformers_version"],
        },
        pip_check="ok",
        dependency_freeze_sha256=dependency_digest,
        installed_distributions_sha256=installed_digest,
        release_age_override_cutoff=(FRESH_RELEASE_CUTOFF if allow_fresh_pinned_runtime else None),
    )


def verify_runtime_attestation(
    *,
    runtime_root: str | Path,
    run_command,
) -> dict[str, str | int | None]:
    """Reject source, package, or dependency drift immediately before serve."""

    root = Path(runtime_root)
    manifest = load_runtime_manifest(root)
    _verify_pinned_sources(run_command, root)
    _require_native_metal_artifacts(root / "build" / "vllm-metal")

    worker_python = root / "worker-venv" / "bin" / "python"
    facts = _installed_runtime_facts(
        _run_worker_command(run_command, _runtime_probe_command(worker_python))
    )
    _verify_worker_dependencies(run_command, worker_python)
    if (
        _dependency_freeze_digest(run_command, worker_python)
        != manifest["dependency_freeze_sha256"]
    ):
        raise WorkerProvisionError("worker dependency freeze does not match its manifest")
    if (
        _installed_distribution_digest(run_command, worker_python)
        != manifest["installed_distributions_sha256"]
    ):
        raise WorkerProvisionError("installed worker bytes do not match their manifest")
    if facts["python_version"] != manifest["python_version"]:
        raise WorkerProvisionError("worker Python version does not match its manifest")
    return manifest


def _require_pristine_destination(root: Path) -> None:
    source_root = root / "build"
    if source_root.exists():
        raise WorkerProvisionError("worker source build directory already exists")
    venv = root / "worker-venv"
    if venv.exists() and not _is_pristine_venv(venv):
        raise WorkerProvisionError("worker virtual environment is not pristine")


def _is_pristine_venv(venv: Path) -> bool:
    try:
        configuration = (venv / "pyvenv.cfg").is_file()
        package_entries = list((venv / "lib" / "python3.12" / "site-packages").iterdir())
    except OSError:
        return False
    permitted = {"__pycache__", "_virtualenv.py", "_virtualenv.pth"}
    return configuration and all(entry.name in permitted for entry in package_entries)


def _require_metal_toolchain(run_command) -> None:
    try:
        _run_worker_command(
            run_command,
            ("xcrun", "-sdk", "macosx", "metal", "--version"),
        )
    except WorkerProvisionError as exc:
        raise WorkerProvisionError(
            "Xcode Metal Toolchain is unavailable; install it with "
            "xcodebuild -downloadComponent MetalToolchain"
        ) from exc


def _require_native_metal_artifacts(metal_source: Path) -> None:
    artifact_directory = metal_source / "vllm_metal" / "metal"
    try:
        artifacts = tuple(artifact_directory.iterdir())
    except OSError as exc:
        raise WorkerProvisionError("native artifacts are unavailable for Metal") from exc
    has_native_extension = any(
        artifact.name.startswith("_paged_ops")
        and artifact.suffix == ".so"
        and artifact.is_file()
        and not artifact.is_symlink()
        and artifact.stat().st_size > 0
        for artifact in artifacts
    )
    has_shader_library = any(
        artifact.suffix == ".metallib"
        and artifact.is_file()
        and not artifact.is_symlink()
        and artifact.stat().st_size > 0
        for artifact in artifacts
    )
    if not has_native_extension or not has_shader_library:
        raise WorkerProvisionError("native artifacts are unavailable for Metal")


def _verify_pinned_sources(run_command, runtime_root: Path) -> None:
    sources = (
        (runtime_root / "build" / "vllm-metal", PINNED_RUNTIME.metal_revision),
        (runtime_root / "build" / "vllm", PINNED_RUNTIME.vllm_revision),
    )
    for source, expected_revision in sources:
        revision = _run_worker_command(
            run_command,
            ("git", "-C", str(source), "rev-parse", "HEAD"),
        )
        if revision.strip() != expected_revision:
            raise WorkerProvisionError("checked out worker source revision does not match the pin")
        status = _run_worker_command(
            run_command,
            ("git", "-C", str(source), "status", "--porcelain=v1", "--untracked-files=no"),
        )
        if status.strip():
            raise WorkerProvisionError("pinned worker source contains tracked modifications")


def _run_worker_command(
    run_command,
    argv: tuple[str, ...],
    *,
    cwd: Path | None = None,
    environment: dict[str, str] | None = None,
) -> str:
    command_environment = _sanitized_environment(environment)
    try:
        result = run_command(
            argv,
            cwd=str(cwd) if cwd is not None else None,
            env=command_environment,
            check=True,
            capture_output=True,
            text=True,
        )
    except Exception as exc:
        raise WorkerProvisionError("pinned worker build command failed") from exc
    stdout = getattr(result, "stdout", "")
    if not isinstance(stdout, str):
        raise WorkerProvisionError("pinned worker build command returned invalid output")
    return stdout


def _verify_worker_dependencies(run_command, worker_python: Path) -> None:
    try:
        _run_worker_command(
            run_command,
            ("uv", "pip", "check", "--python", str(worker_python)),
        )
    except WorkerProvisionError as exc:
        raise WorkerProvisionError("pinned worker dependency check failed") from exc


def _dependency_freeze_digest(run_command, worker_python: Path) -> str:
    frozen = _run_worker_command(
        run_command,
        ("uv", "pip", "freeze", "--python", str(worker_python)),
    )
    normalized = "\n".join(
        sorted(_canonical_freeze_line(line) for line in frozen.splitlines() if line.strip())
    )
    if not normalized:
        raise WorkerProvisionError("pinned worker dependency freeze is empty")
    return f"sha256:{hashlib.sha256((normalized + chr(10)).encode()).hexdigest()}"


def _installed_distribution_digest(run_command, worker_python: Path) -> str:
    script = """
import hashlib
import importlib.metadata
import json
from pathlib import Path

digest = hashlib.sha256()
for name in ("vllm", "vllm-metal"):
    distribution = importlib.metadata.distribution(name)
    direct_url = distribution.read_text("direct_url.json")
    if direct_url:
        metadata = json.loads(direct_url)
        if metadata.get("dir_info", {}).get("editable") is True:
            raise RuntimeError(f"{name} must not be installed editable")
    files = distribution.files
    if not files:
        raise RuntimeError(f"{name} has no installed file record")
    for relative in sorted(files, key=str):
        path = Path(distribution.locate_file(relative))
        if path.is_symlink() or not path.is_file():
            raise RuntimeError(f"{name} contains an invalid installed file")
        digest.update(name.encode())
        digest.update(b"\\0")
        digest.update(str(relative).encode())
        digest.update(b"\\0")
        digest.update(path.read_bytes())
        digest.update(b"\\0")
print("sha256:" + digest.hexdigest())
""".strip()
    output = _run_worker_command(
        run_command,
        (str(worker_python), "-c", script),
    ).strip()
    if re.fullmatch(r"sha256:[0-9a-f]{64}", output) is None:
        raise WorkerProvisionError("installed distribution digest is invalid")
    return output


def _canonical_freeze_line(value: str) -> str:
    line = value.strip()
    expected_local_packages = {
        "vllm": PINNED_RUNTIME.vllm_version,
        "vllm-metal": PINNED_RUNTIME.vllm_metal_version,
    }
    direct_match = re.fullmatch(r"([A-Za-z0-9_.-]+)\s+@\s+file://.+", line)
    if direct_match is not None:
        package = direct_match.group(1).lower().replace("_", "-")
        if package in expected_local_packages:
            return f"{package}=={expected_local_packages[package]}"
        raise WorkerProvisionError("dependency freeze contains an unexpected local package")
    if line.startswith("-e "):
        raise WorkerProvisionError("dependency freeze contains an editable package")
    return line


def _sanitized_environment(overrides: dict[str, str] | None = None) -> dict[str, str]:
    return sanitized_subprocess_environment(
        os.environ,
        overrides=overrides,
    )


def _runtime_probe_command(worker_python: Path) -> tuple[str, ...]:
    return (
        str(worker_python),
        "-c",
        (
            "import importlib.metadata, json, platform, transformers, vllm, vllm_metal; "
            "print(json.dumps({'python_version': platform.python_version(), "
            "'architecture': platform.machine(), "
            "'vllm_version': vllm.__version__, "
            "'vllm_metal_version': importlib.metadata.version('vllm-metal'), "
            "'transformers_version': transformers.__version__}))"
        ),
    )


def _runtime_facts(stdout: str) -> dict[str, str]:
    records = [line for line in stdout.splitlines() if line.strip()]
    if not records:
        raise WorkerProvisionError("worker runtime probe returned invalid output")
    try:
        facts = json.loads(records[-1])
    except json.JSONDecodeError as exc:
        raise WorkerProvisionError("worker runtime probe returned invalid output") from exc
    if type(facts) is not dict or set(facts) != {"python_version", "architecture"}:
        raise WorkerProvisionError("worker runtime probe returned invalid facts")
    if not all(type(value) is str and value for value in facts.values()):
        raise WorkerProvisionError("worker runtime probe returned invalid facts")
    return facts


def _installed_runtime_facts(stdout: str) -> dict[str, str]:
    records = [line for line in stdout.splitlines() if line.strip()]
    if not records:
        raise WorkerProvisionError("worker runtime probe returned invalid output")
    try:
        facts = json.loads(records[-1])
    except json.JSONDecodeError as exc:
        raise WorkerProvisionError("worker runtime probe returned invalid output") from exc
    expected_fields = {
        "python_version",
        "architecture",
        "vllm_version",
        "vllm_metal_version",
        "transformers_version",
    }
    if type(facts) is not dict or set(facts) != expected_fields:
        raise WorkerProvisionError("worker runtime probe returned invalid facts")
    if not all(type(value) is str and value for value in facts.values()):
        raise WorkerProvisionError("worker runtime probe returned invalid facts")
    if facts["architecture"] != "arm64" or not facts["python_version"].startswith("3.12."):
        raise WorkerProvisionError("worker requires native arm64 Python 3.12")
    expected_versions = {
        "vllm_version": PINNED_RUNTIME.vllm_version,
        "vllm_metal_version": PINNED_RUNTIME.vllm_metal_version,
        "transformers_version": PINNED_RUNTIME.transformers_version,
    }
    if any(facts[key] != value for key, value in expected_versions.items()):
        raise WorkerProvisionError("worker package versions do not match the pinned runtime")
    return facts


def _verify_source_revision(command: ProvisionCommand, stdout: str) -> None:
    if command.argv[-2:] != ("rev-parse", "HEAD"):
        return
    source = command.argv[2]
    expected = (
        PINNED_RUNTIME.metal_revision
        if source.endswith("/vllm-metal")
        else PINNED_RUNTIME.vllm_revision
    )
    if stdout.strip() != expected:
        raise WorkerProvisionError("checked out worker source revision does not match the pin")


def _require_private_directory(path: Path) -> None:
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        metadata = path.lstat()
    except OSError as exc:
        raise WorkerProvisionError("worker runtime directory is unavailable") from exc
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) != 0o700
    ):
        raise WorkerProvisionError(
            "worker runtime directory must be a current-user mode-0700 directory"
        )


def _matching_chat_template(value: str | Path, expected_fingerprint: str) -> Path:
    path = Path(value)
    try:
        metadata = os.lstat(path)
    except OSError as exc:
        raise WorkerConfigurationError("chat template cannot be inspected") from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise WorkerConfigurationError("chat template must be a regular non-symlink file")
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise WorkerConfigurationError("chat template cannot be read") from exc
    if f"sha256:{digest}" != expected_fingerprint:
        raise WorkerConfigurationError("chat template fingerprint does not match provider config")
    return path


if __name__ == "__main__":
    raise SystemExit(main())
