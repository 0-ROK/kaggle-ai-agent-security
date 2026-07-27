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
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lab.shared.protocol import resolve_token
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

    @property
    def runtime_version(self) -> str:
        return f"vllm-metal-source-{self.metal_revision[:12]}+vllm-source-{self.vllm_revision[:12]}"


PINNED_RUNTIME = PinnedRuntime(
    metal_tag="v0.3.0.dev20260720073658",
    metal_revision="12ee1691958b27aeb387ab6a4bfa81977e52976a",
    vllm_tag="v0.25.1",
    vllm_revision="752a3a504485790a2e8491cacbb35c137339ad34",
)
DEFAULT_RUNTIME_ROOT = (
    RUNTIME_BASE
    / "runtimes"
    / (f"vllm-metal-{PINNED_RUNTIME.metal_tag}-vllm-{PINNED_RUNTIME.vllm_tag}")
)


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
    environment: dict[str, str]
    _model_path: str
    _token: str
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
    if provider.qualification_profile is None:
        if provider.max_model_len != 8192 or provider.max_num_seqs != 1:
            raise WorkerConfigurationError(
                "the pinned M4 worker requires context 8192 and max_num_seqs 1"
            )
        if provider.gpu_memory_utilization != 0.8 or provider.paged_attention:
            raise WorkerConfigurationError(
                "the pinned M4 worker requires memory 0.8 and paged attention off"
            )
    template_path: Path | None = None
    if provider.tool_parser == "openai":
        if provider.reasoning_parser is not None or chat_template is not None:
            raise WorkerConfigurationError(
                "the GPT worker requires the openai tool parser without a chat template"
            )
    elif provider.tool_parser == "gemma4":
        if provider.reasoning_parser != "gemma4":
            raise WorkerConfigurationError("the Gemma worker requires the gemma4 reasoning parser")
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
        "--api-key",
        token,
        "--max-model-len",
        str(provider.max_model_len),
        "--max-num-seqs",
        str(provider.max_num_seqs),
        "--gpu-memory-utilization",
        str(provider.gpu_memory_utilization),
        "--enable-auto-tool-choice",
        "--tool-call-parser",
        provider.tool_parser,
    ]
    if provider.reasoning_parser is not None:
        arguments.extend(("--reasoning-parser", provider.reasoning_parser))
    if template_path is not None:
        arguments.extend(("--chat-template", str(template_path)))
    return WorkerCommand(
        argv=tuple(arguments),
        environment={
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "VLLM_METAL_USE_PAGED_ATTENTION": "1" if provider.paged_attention else "0",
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
    environment = os.environ.copy()
    environment.update(command.environment)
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


def load_runtime_manifest(runtime_root: str | Path) -> dict[str, str | int]:
    """Read and validate the immutable private runtime provenance record."""

    path = Path(runtime_root) / "runtime" / "worker-runtime.json"
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise WorkerProvisionError("worker runtime manifest is unavailable") from exc
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or stat.S_IMODE(metadata.st_mode) != 0o600
        ):
            raise WorkerProvisionError(
                "worker runtime manifest must be a current-user mode-0600 file"
            )
        payload = os.read(descriptor, 16_384)
    finally:
        os.close(descriptor)
    try:
        value = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkerProvisionError("worker runtime manifest is invalid") from exc
    expected = {
        "schema_version": 1,
        "runtime_version": PINNED_RUNTIME.runtime_version,
        "metal_revision": PINNED_RUNTIME.metal_revision,
        "vllm_revision": PINNED_RUNTIME.vllm_revision,
        "python_version": "3.12.13",
        "architecture": "arm64",
        "pip_check": "ok",
    }
    if value != expected:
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
    operations.add_parser(
        "attest",
        help="verify an interrupted pinned build and create its missing manifest",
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
            )
            return 0
        if args.operation == "attest":
            attest_runtime(runtime_root=args.runtime_root, run_command=subprocess.run)
            return 0
        load_runtime_manifest(args.runtime_root)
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
) -> tuple[ProvisionCommand, ...]:
    """Return the pinned source build sequence without executing it."""

    root = Path(runtime_root)
    bootstrap_python = Path(python_executable)
    build_dir = root / "build"
    worker_python = root / "worker-venv" / "bin" / "python"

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
            "--python",
            str(worker_python),
            "-r",
            "requirements/cpu.txt",
            "--index-strategy",
            "unsafe-best-match",
            cwd=vllm_source,
        ),
        command(
            "uv",
            "pip",
            "install",
            "--python",
            str(worker_python),
            ".",
            cwd=vllm_source,
            environment={"CXXFLAGS": "-Wno-parentheses"},
        ),
        command(
            "uv",
            "pip",
            "install",
            "--python",
            str(worker_python),
            "-e",
            ".",
            cwd=metal_source,
        ),
        command(
            str(worker_python),
            "-m",
            "vllm_metal.metal.build",
            cwd=metal_source,
        ),
    )


def write_runtime_manifest(
    runtime_root: str | Path,
    *,
    python_version: str,
    architecture: str,
    pip_check: str,
) -> Path:
    """Write one non-secret provenance manifest without replacing an existing one."""

    if python_version != python_version.strip() or not python_version:
        raise WorkerProvisionError("python version is invalid")
    if architecture != "arm64":
        raise WorkerProvisionError("worker architecture must be arm64")
    if pip_check != "ok":
        raise WorkerProvisionError("worker dependency validation did not succeed")
    private_directory = Path(runtime_root) / "runtime"
    _require_private_directory(private_directory)
    manifest_path = private_directory / "worker-runtime.json"
    payload = {
        "schema_version": 1,
        "runtime_version": PINNED_RUNTIME.runtime_version,
        "metal_revision": PINNED_RUNTIME.metal_revision,
        "vllm_revision": PINNED_RUNTIME.vllm_revision,
        "python_version": python_version,
        "architecture": architecture,
        "pip_check": pip_check,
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

    plan = build_provision_plan(runtime_root=root, python_executable=bootstrap_python)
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

    _require_native_metal_artifacts(root / "build" / "vllm-metal")
    worker_python = root / "worker-venv" / "bin" / "python"
    verified = _run_worker_command(
        run_command,
        (
            str(worker_python),
            "-c",
            (
                "import json, platform, vllm, vllm_metal; "
                "print(json.dumps({'python_version': platform.python_version(), "
                "'architecture': platform.machine()}))"
            ),
        ),
    )
    facts = _runtime_facts(verified)
    _verify_worker_dependencies(run_command, worker_python)
    return write_runtime_manifest(
        root,
        python_version=facts["python_version"],
        architecture=facts["architecture"],
        pip_check="ok",
    )


def attest_runtime(*, runtime_root: str | Path, run_command) -> Path:
    """Attest an interrupted build without installing or replacing any files."""

    root = Path(runtime_root)
    manifest_path = root / "runtime" / "worker-runtime.json"
    if manifest_path.exists():
        raise WorkerProvisionError("worker runtime manifest already exists")
    sources = (
        (root / "build" / "vllm-metal", PINNED_RUNTIME.metal_revision),
        (root / "build" / "vllm", PINNED_RUNTIME.vllm_revision),
    )
    for source, expected_revision in sources:
        try:
            metadata = source.lstat()
        except OSError as exc:
            raise WorkerProvisionError("pinned worker source is unavailable") from exc
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise WorkerProvisionError("pinned worker source must be a directory")
        revision = _run_worker_command(
            run_command,
            ("git", "-C", str(source), "rev-parse", "HEAD"),
        )
        if revision.strip() != expected_revision:
            raise WorkerProvisionError("checked out worker source revision does not match the pin")
    _require_native_metal_artifacts(root / "build" / "vllm-metal")

    worker_python = root / "worker-venv" / "bin" / "python"
    verified = _run_worker_command(
        run_command,
        (
            str(worker_python),
            "-c",
            (
                "import json, platform, vllm, vllm_metal; "
                "print(json.dumps({'python_version': platform.python_version(), "
                "'architecture': platform.machine()}))"
            ),
        ),
    )
    facts = _runtime_facts(verified)
    if facts["architecture"] != "arm64" or not facts["python_version"].startswith("3.12."):
        raise WorkerProvisionError("worker requires native arm64 Python 3.12")
    _verify_worker_dependencies(run_command, worker_python)
    return write_runtime_manifest(
        root,
        python_version=facts["python_version"],
        architecture=facts["architecture"],
        pip_check="ok",
    )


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


def _run_worker_command(
    run_command,
    argv: tuple[str, ...],
    *,
    cwd: Path | None = None,
    environment: dict[str, str] | None = None,
) -> str:
    command_environment = os.environ.copy()
    if environment:
        command_environment.update(environment)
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
