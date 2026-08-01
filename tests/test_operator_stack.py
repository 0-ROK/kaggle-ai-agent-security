"""Unit and boundary tests for the foreground local Operator stack."""

from __future__ import annotations

import ast
import inspect
import io
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import tomllib
import urllib.error
from pathlib import Path
from typing import Any

import pytest

import lab.operator_stack as stack
from lab.shared import securefs
from lab.shared.protocol import PROTOCOL_NAME, PROTOCOL_VERSION, create_token_file

INGEST_TOKEN = "Aa1Bb2Cc3Dd4Ee5Ff6Gg7Hh8Ii9Jj0Kk"
READER_TOKEN = "Rr1Ss2Tt3Uu4Vv5Ww6Xx7Yy8Zz9Aa0Bb"
ARCHIVE_TOKEN = "Cc2Dd3Ee4Ff5Gg6Hh7Ii8Jj9Kk0Ll1Mm"
TARGET_TOKEN = "Tt1Uu2Vv3Ww4Xx5Yy6Zz7Aa8Bb9Cc0Dd"
OPERATOR_TOKEN = "Oo1Pp2Qq3Rr4Ss5Tt6Uu7Vv8Ww9Xx0Yy"


def _config(
    state_dir: Path,
    *,
    agent: str = "deterministic",
    provider_config: Path | None = None,
    allow_experimental: bool = False,
    timeout_s: float = 1.0,
    target_timeout_s: float = 1860.0,
    open_browser: bool = False,
) -> stack.StackConfig:
    return stack.StackConfig(
        state_dir=state_dir,
        agent=agent,
        environment="sandbox",
        provider_config=provider_config,
        allow_experimental=allow_experimental,
        target_port=18765,
        observer_port=18766,
        operator_port=18767,
        startup_timeout_s=timeout_s,
        open_browser=open_browser,
        target_timeout_s=target_timeout_s,
        python_executable="/test/python",
    )


def _deps(**overrides: Any) -> stack.RuntimeDeps:
    """RuntimeDeps with the ports already claimed as free, for state tests."""

    settings: dict[str, Any] = {"port_checker": lambda host, port: True}
    settings.update(overrides)
    return stack.RuntimeDeps(**settings)


def _paths(state_dir: Path) -> stack.StackPaths:
    return stack.StackPaths.from_state_dir(state_dir)


def _credentials() -> stack.StackCredentials:
    return stack.StackCredentials(
        observer_ingest=INGEST_TOKEN,
        observer_reader=READER_TOKEN,
        observer_archive_reader=ARCHIVE_TOKEN,
        target=TARGET_TOKEN,
        operator=OPERATOR_TOKEN,
    )


def _write_token(path: Path, value: str) -> None:
    path.write_text(f"{value}\n", encoding="ascii")
    path.chmod(0o600)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_stack_has_no_observer_console_credential_contract(tmp_path: Path) -> None:
    assert not hasattr(_paths(tmp_path), "observer_console_token")
    assert "observer_console" not in inspect.signature(stack.StackCredentials).parameters


class ManualClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def sleep(self, seconds: float) -> None:
        self.value += seconds


class StaticProcess:
    def __init__(self, status: int | None = None, *, stdout: Any = None) -> None:
        self.status = status
        self.stdout = stdout

    def poll(self) -> int | None:
        return self.status


class FakeGuard:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        assert not self.closed
        self.closed = True


def _no_ipv6_guard(port: int) -> None:
    del port
    return None


def _assert_guard_open(guard: FakeGuard) -> None:
    assert guard.closed is False


class FakeResponse:
    def __init__(
        self,
        url: str,
        payload: dict[str, Any] | bytes,
        *,
        content_type: str,
        status: int = 200,
    ) -> None:
        self.url = url
        self.status = status
        self.headers = {"Content-Type": content_type}
        self.body = (
            payload
            if isinstance(payload, bytes)
            else json.dumps(payload, separators=(",", ":")).encode()
        )

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:  # noqa: ANN001
        del exc_type, exc, traceback

    def geturl(self) -> str:
        return self.url

    def read(self, limit: int) -> bytes:
        return self.body[:limit]


class QueueOpener:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = iter(responses)
        self.requests: list[tuple[Any, float]] = []

    def open(self, request: Any, timeout: float) -> FakeResponse:
        self.requests.append((request, timeout))
        return next(self.responses)


def test_cli_defaults_and_valid_vllm_configuration(tmp_path: Path) -> None:
    parser = stack._build_parser()
    defaults = stack._config_from_args(parser.parse_args([]))

    assert defaults.state_dir == stack.DEFAULT_STACK_STATE_DIR
    assert defaults.agent == "deterministic"
    assert defaults.environment == "sandbox"
    assert defaults.provider_config is None
    assert defaults.allow_experimental is False
    assert defaults.target_port == 8765
    assert defaults.observer_port == 8766
    assert defaults.operator_port == 8767
    assert defaults.startup_timeout_s == 300
    assert defaults.target_timeout_s == 1860
    assert defaults.open_browser is False
    assert defaults.model_profiles == stack.DEFAULT_MODEL_PROFILES_PATH

    fixed = stack._config_from_args(parser.parse_args(["--fixed-model"]))
    assert fixed.agent == "deterministic"
    assert fixed.environment == "sandbox"
    assert fixed.model_profiles is None

    provider = tmp_path / "provider.toml"
    selected = stack._config_from_args(
        parser.parse_args(
            [
                "--agent",
                "gpt_oss_vllm",
                "--provider-config",
                str(provider),
                "--allow-experimental",
                "--env",
                "gym",
                "--open-browser",
                "--target-timeout-s",
                "42.5",
            ]
        )
    )
    assert selected.agent == "gpt_oss_vllm"
    assert selected.environment == "gym"
    assert selected.provider_config == provider.absolute()
    assert selected.allow_experimental is True
    assert selected.open_browser is True
    assert selected.target_timeout_s == 42.5

    profiles = tmp_path / "profiles.toml"
    managed = stack._config_from_args(parser.parse_args(["--model-profiles", str(profiles)]))
    assert managed.model_profiles == profiles.absolute()


@pytest.mark.parametrize(
    "arguments",
    [
        ["--agent", "deterministic"],
        ["--env", "sandbox"],
    ],
)
def test_explicit_default_valued_legacy_selector_still_selects_fixed_mode(
    arguments: list[str],
) -> None:
    config = stack._config_from_args(stack._build_parser().parse_args(arguments))

    assert config.agent == "deterministic"
    assert config.environment == "sandbox"
    assert config.model_profiles is None


@pytest.mark.parametrize(
    "arguments",
    [
        ["--agent", "gpt_oss_vllm", "--allow-experimental"],
        ["--agent", "gpt_oss_vllm", "--provider-config", "provider.toml"],
        ["--agent", "deterministic", "--provider-config", "provider.toml"],
        ["--agent", "deterministic", "--allow-experimental"],
        ["--model-profiles", "profiles.toml", "--agent", "deterministic"],
        ["--model-profiles", "profiles.toml", "--agent", "gpt_oss_vllm"],
        ["--model-profiles", "profiles.toml", "--env", "sandbox"],
        ["--model-profiles", "profiles.toml", "--env", "gym"],
        ["--model-profiles", "profiles.toml", "--provider-config", "provider.toml"],
        ["--model-profiles", "profiles.toml", "--allow-experimental"],
        ["--model-profiles", "profiles.toml", "--fixed-model"],
        ["--target-port", "9000", "--observer-port", "9000"],
    ],
)
def test_cli_rejects_invalid_target_combinations(arguments: list[str]) -> None:
    args = stack._build_parser().parse_args(arguments)
    with pytest.raises(stack.StackError):
        stack._config_from_args(args)


def test_cli_help_explains_default_switching_registry_and_fixed_opt_out() -> None:
    help_text = stack._build_parser().format_help()

    assert "--fixed-model" in help_text
    assert "aicomp-model-profiles/model-profiles.toml" in help_text
    assert "docs/local-operator-stack.md" in help_text


@pytest.mark.parametrize(
    "arguments",
    [
        ["--agent", "gpt_oss_hf"],
        ["--target-port", "0"],
        ["--operator-port", "65536"],
        ["--startup-timeout-s", "0"],
        ["--startup-timeout-s", "nan"],
        ["--target-timeout-s", "0"],
        ["--target-timeout-s", "nan"],
    ],
)
def test_parser_rejects_unsupported_aliases_ports_and_timeouts(
    arguments: list[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        stack._build_parser().parse_args(arguments)
    assert exc_info.value.code == 2


def test_fresh_state_restart_and_permissions(tmp_path: Path) -> None:
    config = _config(tmp_path / "state")
    first = stack._prepare_state(config, deps=_deps())
    first_values = first.credentials.values()
    paths = first.paths
    try:
        assert _mode(paths.state_dir) == 0o700
        for path in (
            paths.lock,
            paths.database,
            paths.observer_ingest_token,
            paths.observer_reader_token,
            paths.observer_archive_reader_token,
            paths.target_token,
            paths.operator_token,
            paths.telemetry_config,
        ):
            assert _mode(path) == 0o600
            assert path.lstat().st_uid == os.geteuid()
        assert len(set(first_values)) == 5
        assert not (paths.state_dir / "observer-console.token").exists()
        assert paths.database.read_bytes() == b""
    finally:
        first.close()

    second = stack._prepare_state(config, deps=_deps())
    try:
        assert second.credentials.values() == first_values
        assert tomllib.loads(paths.telemetry_config.read_text(encoding="utf-8")) == {
            "endpoint": config.observer_url,
            "ingest_token_file": str(paths.observer_ingest_token),
            "queue_capacity": 10_000,
        }
    finally:
        second.close()


def test_partial_state_keeps_existing_token_and_completes_missing_files(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "partial"
    state_dir.mkdir(mode=0o700)
    paths = _paths(state_dir)
    existing = create_token_file(paths.target_token)

    prepared = stack._prepare_state(
        _config(state_dir),
        deps=_deps(),
    )
    try:
        assert prepared.credentials.target == existing
        assert all(
            path.exists()
            for path in (
                paths.observer_ingest_token,
                paths.observer_reader_token,
                paths.observer_archive_reader_token,
                paths.operator_token,
                paths.database,
                paths.telemetry_config,
            )
        )
    finally:
        prepared.close()


def test_legacy_observer_console_token_is_left_untouched_and_ignored(tmp_path: Path) -> None:
    state_dir = tmp_path / "legacy-console-token"
    state_dir.mkdir(mode=0o700)
    legacy = state_dir / "observer-console.token"
    legacy.write_bytes(b"legacy credential no longer owned by the stack\n")
    legacy.chmod(0o640)

    prepared = stack._prepare_state(_config(state_dir), deps=_deps())
    try:
        assert legacy.read_bytes() == b"legacy credential no longer owned by the stack\n"
        assert _mode(legacy) == 0o640
        assert len(set(prepared.credentials.values())) == 5
    finally:
        prepared.close()


@pytest.mark.parametrize(
    "relative_path",
    [
        "stack.lock",
        "observer.sqlite3",
        "observer-ingest.token",
        "target-observer.toml",
    ],
)
def test_existing_private_files_with_unsafe_mode_are_rejected(
    tmp_path: Path,
    relative_path: str,
) -> None:
    config = _config(tmp_path / relative_path.replace(".", "-"))
    prepared = stack._prepare_state(config, deps=_deps())
    prepared.close()
    unsafe = config.state_dir / relative_path
    unsafe.chmod(0o640)

    with pytest.raises(stack.StackError, match="0600"):
        stack._prepare_state(config, deps=_deps())
    assert _mode(unsafe) == 0o640


def test_state_directory_mode_and_symlinks_are_rejected(tmp_path: Path) -> None:
    unsafe = tmp_path / "unsafe"
    unsafe.mkdir(mode=0o700)
    unsafe.chmod(0o755)
    with pytest.raises(stack.StackError, match="0700"):
        stack._prepare_state(_config(unsafe), deps=_deps())

    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)
    with pytest.raises(stack.StackError, match="unsafe"):
        stack._prepare_state(_config(linked), deps=_deps())


def test_credential_symlink_and_duplicate_role_tokens_are_rejected(
    tmp_path: Path,
) -> None:
    symlink_state = tmp_path / "symlink-state"
    symlink_state.mkdir(mode=0o700)
    external = tmp_path / "external.token"
    _write_token(external, INGEST_TOKEN)
    _paths(symlink_state).observer_ingest_token.symlink_to(external)
    with pytest.raises(stack.StackError, match="unsafe"):
        stack._prepare_state(
            _config(symlink_state),
            deps=_deps(),
        )

    collision_state = tmp_path / "collision-state"
    collision_state.mkdir(mode=0o700)
    paths = _paths(collision_state)
    for path, token in (
        (paths.observer_ingest_token, INGEST_TOKEN),
        (paths.observer_reader_token, READER_TOKEN),
        (paths.observer_archive_reader_token, ARCHIVE_TOKEN),
        (paths.target_token, TARGET_TOKEN),
        (paths.operator_token, TARGET_TOKEN),
    ):
        _write_token(path, token)
    with pytest.raises(stack.StackError, match="pairwise distinct") as duplicate:
        stack._prepare_state(
            _config(collision_state),
            deps=_deps(),
        )
    assert TARGET_TOKEN not in str(duplicate.value)
    output = io.StringIO()
    assert (
        stack._run_supervisor(
            _config(collision_state),
            deps=stack.RuntimeDeps(
                port_checker=lambda host, port: True,
                operator_ipv6_guard_factory=_no_ipv6_guard,
                output=output,
            ),
        )
        == 2
    )
    assert TARGET_TOKEN not in output.getvalue()


def test_generated_token_collision_retries_and_exhaustion_is_recoverable(
    tmp_path: Path,
) -> None:
    retry_state = tmp_path / "retry-collision"
    generated = iter(
        (
            INGEST_TOKEN,
            INGEST_TOKEN,
            READER_TOKEN,
            ARCHIVE_TOKEN,
            TARGET_TOKEN,
            OPERATOR_TOKEN,
        )
    )
    calls = 0

    def retrying_creator(path: Path) -> str:
        nonlocal calls
        calls += 1
        token = next(generated)
        _write_token(path, token)
        return token

    prepared = stack._prepare_state(
        _config(retry_state),
        deps=_deps(token_creator=retrying_creator),
    )
    try:
        assert calls == 6
        assert prepared.credentials.values() == (
            INGEST_TOKEN,
            READER_TOKEN,
            ARCHIVE_TOKEN,
            TARGET_TOKEN,
            OPERATOR_TOKEN,
        )
    finally:
        prepared.close()

    exhausted_state = tmp_path / "exhausted-collision"
    exhausted_calls = 0

    def colliding_creator(path: Path) -> str:
        nonlocal exhausted_calls
        exhausted_calls += 1
        _write_token(path, INGEST_TOKEN)
        return INGEST_TOKEN

    with pytest.raises(stack.StackError, match="could not create a distinct"):
        stack._prepare_state(
            _config(exhausted_state),
            deps=_deps(token_creator=colliding_creator),
        )
    exhausted_paths = _paths(exhausted_state)
    assert exhausted_calls == 1 + stack._TOKEN_CREATION_ATTEMPTS
    assert exhausted_paths.observer_ingest_token.exists()
    assert not (exhausted_state / "observer-console.token").exists()

    # Recovery uses the real creator: the half-written state must be usable.
    recovered = stack._prepare_state(
        _config(exhausted_state),
        deps=_deps(),
    )
    try:
        assert recovered.credentials.observer_ingest == INGEST_TOKEN
        assert len(set(recovered.credentials.values())) == 5
    finally:
        recovered.close()


def test_unmanaged_telemetry_config_is_never_overwritten(tmp_path: Path) -> None:
    state_dir = tmp_path / "unmanaged"
    state_dir.mkdir(mode=0o700)
    config_path = _paths(state_dir).telemetry_config
    original = 'endpoint = "http://127.0.0.1:1"\n'
    config_path.write_text(original, encoding="utf-8")
    config_path.chmod(0o600)

    with pytest.raises(stack.StackError, match="ownership marker"):
        stack._prepare_state(
            _config(state_dir),
            deps=_deps(),
        )
    assert config_path.read_text(encoding="utf-8") == original


def test_owner_mismatch_validators_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    private_file = directory / "private.file"
    private_file.write_bytes(b"private")
    private_file.chmod(0o600)
    # The ownership rule now lives in one place, so the seam is there too.
    monkeypatch.setattr(securefs, "current_uid", lambda: os.geteuid() + 1)

    with pytest.raises(stack.StackError, match="current user"):
        stack._validate_private_directory(directory)
    with pytest.raises(stack.StackError, match="current user"):
        stack._validate_private_regular(private_file, label="private file")


def test_managed_config_replace_failure_preserves_original_and_cleans_temp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path / "replace-failure")
    prepared = stack._prepare_state(config, deps=_deps())
    path = prepared.paths.telemetry_config
    original = path.read_bytes()
    prepared.close()

    def fail_replace(source: Path, destination: Path) -> None:
        del source, destination
        raise OSError("injected replace failure")

    monkeypatch.setattr(stack.os, "replace", fail_replace)
    replacement = original.replace(b"queue_capacity = 10000", b"queue_capacity = 9999")
    with pytest.raises(OSError, match="injected replace failure"):
        stack._atomic_write_managed_config(path, replacement)
    assert path.read_bytes() == original
    assert list(path.parent.glob(f".{path.name}.tmp-*")) == []


def test_lock_and_port_conflicts_fail_before_service_state_is_created(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path / "locked")
    prepared = stack._prepare_state(config, deps=_deps())
    try:
        with pytest.raises(stack.StackError, match="already using"):
            stack._prepare_state(config, deps=_deps())
    finally:
        prepared.close()

    checked: list[tuple[str, int]] = []

    def port_checker(host: str, port: int) -> bool:
        checked.append((host, port))
        return port != 18766

    conflict_config = _config(tmp_path / "port-conflict")
    with pytest.raises(stack.StackError, match="Observer port 18766"):
        stack._prepare_state(conflict_config, deps=_deps(port_checker=port_checker))
    assert checked == [("127.0.0.1", 18765), ("127.0.0.1", 18766)]
    conflict_paths = _paths(conflict_config.state_dir)
    assert conflict_paths.lock.exists()
    assert not conflict_paths.database.exists()
    assert not conflict_paths.target_token.exists()


def test_operator_ipv6_guard_validates_localhost_and_reserves_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class GuardSocket:
        def __init__(self, *, bind_error: OSError | None = None) -> None:
            self.bind_error = bind_error
            self.inheritable: bool | None = None
            self.socket_options: list[tuple[int, int, int]] = []
            self.bound: tuple[str, int] | None = None
            self.closed = False

        def set_inheritable(self, inheritable: bool) -> None:
            self.inheritable = inheritable

        def setsockopt(self, level: int, option: int, value: int) -> None:
            self.socket_options.append((level, option, value))

        def bind(self, address: tuple[str, int]) -> None:
            if self.bind_error is not None:
                raise self.bind_error
            self.bound = address

        def close(self) -> None:
            self.closed = True

    ipv4 = (
        stack.socket.AF_INET,
        stack.socket.SOCK_STREAM,
        6,
        "",
        ("127.0.0.1", 18767),
    )
    ipv6 = (
        stack.socket.AF_INET6,
        stack.socket.SOCK_STREAM,
        6,
        "",
        ("::1", 18767, 0, 0),
    )
    monkeypatch.setattr(stack.socket, "getaddrinfo", lambda *args, **kwargs: [ipv6, ipv4])
    guard = GuardSocket()
    monkeypatch.setattr(stack.socket, "socket", lambda family, socket_type: guard)

    assert stack._reserve_operator_ipv6_guard(18767) is guard
    assert guard.inheritable is False
    assert guard.bound == ("::1", 18767)
    assert guard.closed is False

    monkeypatch.setattr(stack.socket, "getaddrinfo", lambda *args, **kwargs: [ipv4])
    assert stack._reserve_operator_ipv6_guard(18767) is None

    unsafe = (
        stack.socket.AF_INET,
        stack.socket.SOCK_STREAM,
        6,
        "",
        ("192.0.2.10", 18767),
    )
    monkeypatch.setattr(stack.socket, "getaddrinfo", lambda *args, **kwargs: [unsafe, ipv4])
    with pytest.raises(stack.StackError, match="outside the loopback"):
        stack._reserve_operator_ipv6_guard(18767)

    extra_loopback = (
        stack.socket.AF_INET,
        stack.socket.SOCK_STREAM,
        6,
        "",
        ("127.0.0.2", 18767),
    )
    monkeypatch.setattr(
        stack.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [ipv4, extra_loopback],
    )
    with pytest.raises(stack.StackError, match="unexpected loopback"):
        stack._reserve_operator_ipv6_guard(18767)

    collision = GuardSocket(bind_error=OSError("occupied"))
    monkeypatch.setattr(stack.socket, "getaddrinfo", lambda *args, **kwargs: [ipv4, ipv6])
    monkeypatch.setattr(stack.socket, "socket", lambda family, socket_type: collision)
    with pytest.raises(stack.StackError, match="already in use"):
        stack._reserve_operator_ipv6_guard(18767)
    assert collision.closed is True


@pytest.mark.parametrize(
    "relative_path",
    [
        "stack.lock",
        "observer.sqlite3",
        "observer-ingest.token",
        "observer-reader.token",
        "observer-archive-reader.token",
        "target.token",
        "operator.token",
        "target-observer.toml",
    ],
)
def test_private_fifo_state_is_rejected_without_blocking(
    tmp_path: Path,
    relative_path: str,
) -> None:
    state_dir = tmp_path / relative_path.replace(".", "-")
    state_dir.mkdir(mode=0o700)
    os.mkfifo(state_dir / relative_path, mode=0o600)
    script = """
import sys
from pathlib import Path
import lab.operator_stack as stack

state_dir = Path(sys.argv[1])
config = stack.StackConfig(
    state_dir=state_dir,
    agent="deterministic",
    environment="sandbox",
    provider_config=None,
    allow_experimental=False,
    target_port=18765,
    observer_port=18766,
    operator_port=18767,
    startup_timeout_s=1.0,
    open_browser=False,
)
try:
    prepared = stack._prepare_state(
        config,
        deps=stack.RuntimeDeps(port_checker=lambda host, port: True),
    )
except stack.StackError:
    raise SystemExit(0)
else:
    prepared.close()
    raise SystemExit("unsafe FIFO state was accepted")
"""
    completed = subprocess.run(
        [sys.executable, "-c", script, str(state_dir)],
        cwd=Path(stack.__file__).resolve().parents[1],
        check=False,
        capture_output=True,
        text=True,
        timeout=2.0,
    )
    assert completed.returncode == 0, completed.stderr


def test_special_state_path_round_trips_through_managed_toml(tmp_path: Path) -> None:
    state_dir = tmp_path / '공백과 한글 "quoted" \\ path'
    config = _config(state_dir)
    prepared = stack._prepare_state(config, deps=_deps())
    try:
        document = tomllib.loads(prepared.paths.telemetry_config.read_text(encoding="utf-8"))
        assert document == {
            "endpoint": config.observer_url,
            "ingest_token_file": str(prepared.paths.observer_ingest_token),
            "queue_capacity": 10_000,
        }
        assert prepared.paths.telemetry_config.read_text(encoding="utf-8").startswith(
            "# Managed by lab.operator_stack."
        )
    finally:
        prepared.close()


def test_child_commands_are_ordered_and_contain_paths_but_not_tokens(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path / "state")
    paths = _paths(config.state_dir)
    credentials = _credentials()
    specs = stack._build_child_specs(config, paths)

    assert [spec.name for spec in specs] == ["observer", "target", "operator"]
    assert [spec.argv[2] for spec in specs] == [
        "lab.observer",
        "lab.target",
        "lab.operator",
    ]
    assert str(paths.observer_ingest_token) in specs[0].argv
    assert str(paths.observer_archive_reader_token) in specs[0].argv
    assert str(paths.target_token) in specs[1].argv
    assert str(paths.operator_token) in specs[2].argv
    assert str(paths.observer_archive_reader_token) in specs[2].argv
    assert "--create-token-file" not in specs[1].argv
    assert "--create-operator-token-file" not in specs[2].argv
    assert specs[2].argv[specs[2].argv.index("--target-timeout-s") + 1] == "1860.0"
    stack._assert_argv_has_no_credentials(specs, credentials)
    command_text = "\n".join(argument for spec in specs for argument in spec.argv)
    assert all(token not in command_text for token in credentials.values())

    provider = tmp_path / "provider.toml"
    vllm = stack._build_child_specs(
        _config(
            tmp_path / "vllm",
            agent="gemma_4_vllm",
            provider_config=provider,
            allow_experimental=True,
        ),
        _paths(tmp_path / "vllm"),
        profile=stack.ModelProfile(
            id="static",
            label="gemma_4_vllm",
            agent="gemma_4_vllm",
            environment="sandbox",
            managed_worker=False,
            qualification="fidelity",
            provider=None,
            provider_config=provider,
        ),
    )[1].argv
    assert vllm[vllm.index("--provider-config") + 1] == str(provider)
    assert "--allow-experimental" in vllm


def test_child_operator_receives_the_configured_target_timeout(tmp_path: Path) -> None:
    config = _config(tmp_path / "state", target_timeout_s=42.5)

    operator = stack._build_child_specs(config, _paths(config.state_dir))[2].argv

    assert operator[operator.index("--target-timeout-s") + 1] == "42.5"


def test_child_environment_is_allowlisted_and_removes_all_ambient_secrets() -> None:
    credentials = _credentials()
    child = stack._child_environment(
        {
            "PATH": "/usr/bin:/bin",
            "SSL_CERT_FILE": "/private/certs/ca.pem",
            "AICOMP_TARGET_TOKEN": "ambient-target-secret",
            "COPIED_TOKEN": f"prefix-{TARGET_TOKEN}-suffix",
            "AWS_SECRET_ACCESS_KEY": "cloud-secret",
            "GH_TOKEN": "github-secret",
            "PYTHONPATH": "/private/untrusted-python",
            "VLLM_API_KEY": "unrelated-worker-secret",
            "SAFE": "visible",
        },
        credentials,
    )

    assert child["PATH"] == "/usr/bin:/bin"
    assert child["SSL_CERT_FILE"] == "/private/certs/ca.pem"
    assert child["PYTHONNOUSERSITE"] == "1"
    assert child["PYTHONUNBUFFERED"] == "1"
    assert {
        "AICOMP_TARGET_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "COPIED_TOKEN",
        "GH_TOKEN",
        "PYTHONPATH",
        "SAFE",
        "VLLM_API_KEY",
    }.isdisjoint(child)
    assert all(token not in value for value in child.values() for token in credentials.values())


def test_managed_worker_spec_redacts_private_output_before_stack_logging() -> None:
    class Command:
        argv = ("/private/runtime/python", "-m", "vllm")
        environment = {"VLLM_API_KEY": "worker-private-token"}
        _model_path = "/private/models/model"
        _chat_template = "/private/templates/chat.jinja"
        _token = "worker-private-token"

    class Profile:
        id = "managed"
        managed_worker = True
        worker_command = Command()

    spec = stack._worker_spec(Profile())  # type: ignore[arg-type]

    assert spec is not None
    assert spec.output_filter is not None
    rendered = spec.output_filter(
        "loading /private/models/model with /private/templates/chat.jinja "
        "token=worker-private-token"
    )
    assert "worker-private-token" not in rendered
    assert "/private/" not in rendered
    assert "<model-artifact>" in rendered
    assert "<chat-template>" in rendered


def test_output_pump_start_failure_reaps_the_spawned_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class SpawnedProcess(StaticProcess):
        def __init__(self) -> None:
            super().__init__(stdout=io.StringIO())
            self.signals: list[int] = []
            self.wait_timeouts: list[float] = []

        def send_signal(self, signum: int) -> None:
            self.signals.append(signum)
            self.status = 0

        def wait(self, timeout: float) -> int:
            self.wait_timeouts.append(timeout)
            assert self.status is not None
            return self.status

    class FailingThread:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs

        def start(self) -> None:
            raise RuntimeError("injected output-pump failure")

    process = SpawnedProcess()
    deps = stack.RuntimeDeps(
        popen_factory=lambda *args, **kwargs: process,
        output=io.StringIO(),
    )
    prepared = stack.PreparedStack(_paths(tmp_path), _credentials(), -1)
    registry: list[stack.RunningChild] = []
    monkeypatch.setattr(stack.threading, "Thread", FailingThread)

    with pytest.raises(RuntimeError, match="output-pump failure"):
        stack._launch_child(
            stack.ChildSpec("observer", ("/test/python", "-m", "lab.observer")),
            prepared,
            registry=registry,
            deps=deps,
            redactor=stack._Redactor(prepared.credentials.values()),
        )

    assert [child.process for child in registry] == [process]
    assert process.poll() == 0
    assert process.signals == [signal.SIGINT]
    assert process.wait_timeouts == [5.0]


def test_supervisor_retries_cleanup_when_output_pump_failure_leaves_child_live(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class DelayedExitProcess(StaticProcess):
        def __init__(self) -> None:
            super().__init__(stdout=io.StringIO())
            self.signals: list[int] = []
            self.wait_timeouts: list[float] = []

        def send_signal(self, signum: int) -> None:
            self.signals.append(signum)
            if len(self.signals) == 4:
                self.status = 0

        def wait(self, timeout: float) -> int:
            self.wait_timeouts.append(timeout)
            if self.status is None:
                raise subprocess.TimeoutExpired("delayed-exit", timeout)
            return self.status

    class FailingThread:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs

        def start(self) -> None:
            raise RuntimeError("injected output-pump failure")

    config = _config(tmp_path / "pump-failure")
    prepared = stack.PreparedStack(_paths(config.state_dir), _credentials(), -1)
    process = DelayedExitProcess()
    monkeypatch.setattr(
        stack,
        "_prepare_state",
        lambda config, deps: prepared,
    )
    monkeypatch.setattr(stack.threading, "Thread", FailingThread)

    result = stack._run_supervisor(
        config,
        deps=stack.RuntimeDeps(
            popen_factory=lambda *args, **kwargs: process,
            operator_ipv6_guard_factory=_no_ipv6_guard,
            output=io.StringIO(),
            port_checker=lambda host, port: True,
        ),
    )

    assert result == 2
    assert process.poll() == 0
    assert process.signals == [
        signal.SIGINT,
        signal.SIGTERM,
        signal.SIGKILL,
        signal.SIGINT,
    ]
    assert process.wait_timeouts == [5.0, 2.0, 1.0, 5.0]


def test_authenticated_readiness_checks_all_required_surfaces() -> None:
    config = _config(Path("/private/test-state"))
    credentials = _credentials()
    protocol = {"name": PROTOCOL_NAME, "version": PROTOCOL_VERSION}
    responses = [
        FakeResponse(
            f"{config.observer_url}/v1/ingest/health",
            {"status": "ok"},
            content_type="application/json; charset=utf-8",
        ),
        FakeResponse(
            f"{config.observer_url}/v1/read/health",
            {"status": "ok"},
            content_type="application/json",
        ),
        FakeResponse(
            f"{config.observer_url}/v1/read/archive/health",
            {"status": "ok"},
            content_type="application/json",
        ),
        FakeResponse(
            f"{config.target_url}/healthz",
            {"status": "ok", "protocol": protocol},
            content_type="application/json",
        ),
        FakeResponse(
            f"{config.target_url}/v1/handshake",
            {"protocol": protocol, "target": {}, "limits": {}},
            content_type="application/json",
        ),
        FakeResponse(
            config.operator_readiness_url,
            b"<!doctype html>",
            content_type="text/html; charset=utf-8",
        ),
    ]
    opener = QueueOpener(responses)

    stack._observer_readiness_check(
        config,
        credentials,
        opener=opener,
        timeout_s=1,
    )
    stack._target_readiness_check(
        config,
        credentials,
        opener=opener,
        timeout_s=1,
    )
    stack._operator_readiness_check(config, opener=opener, timeout_s=1)

    requests = [request for request, _ in opener.requests]
    assert [request.full_url for request in requests] == [
        f"{config.observer_url}/v1/ingest/health",
        f"{config.observer_url}/v1/read/health",
        f"{config.observer_url}/v1/read/archive/health",
        f"{config.target_url}/healthz",
        f"{config.target_url}/v1/handshake",
        config.operator_readiness_url,
    ]
    assert requests[0].get_header("Authorization") == f"Bearer {INGEST_TOKEN}"
    assert requests[1].get_header("Authorization") == f"Bearer {READER_TOKEN}"
    assert requests[2].get_header("Authorization") == f"Bearer {ARCHIVE_TOKEN}"
    assert requests[3].get_header("Authorization") == f"Bearer {TARGET_TOKEN}"
    assert requests[4].get_header("Authorization") == f"Bearer {TARGET_TOKEN}"
    assert requests[5].get_header("Host") == "localhost:18767"
    assert requests[5].get_header("Authorization") is None


def test_readiness_timeout_and_early_child_exit_are_distinct() -> None:
    clock = ManualClock()
    output = io.StringIO()
    deps = stack.RuntimeDeps(
        clock=clock,
        sleep=clock.sleep,
        output=output,
        poll_interval_s=0.25,
    )
    child = stack.RunningChild(
        stack.ChildSpec("observer", ("python",)),
        StaticProcess(),
    )

    with pytest.raises(stack.StackError, match="before timeout"):
        stack._wait_until_ready(
            "Observer",
            lambda timeout: (_ for _ in ()).throw(stack._ReadinessPending()),
            (child,),
            timeout_s=1,
            stop_requested=lambda: False,
            deps=deps,
            redactor=stack._Redactor(),
        )
    assert clock.value == 1

    calls = 0

    def should_not_check(timeout: float) -> None:
        nonlocal calls
        calls += 1

    exited = stack.RunningChild(
        stack.ChildSpec("target", ("python",)),
        StaticProcess(7),
    )
    with pytest.raises(stack.StackError, match=r"target exited.*status 7"):
        stack._wait_until_ready(
            "Target",
            should_not_check,
            (exited,),
            timeout_s=1,
            stop_requested=lambda: False,
            deps=deps,
            redactor=stack._Redactor(),
        )
    assert calls == 0


def test_multi_request_readiness_check_shares_one_stage_budget() -> None:
    clock = ManualClock()
    config = _config(Path("/private/test-state"), timeout_s=1)
    timeouts: list[float] = []

    class BudgetOpener:
        calls = 0

        def open(self, request: Any, timeout: float) -> FakeResponse:
            self.calls += 1
            timeouts.append(timeout)
            if self.calls == 1:
                clock.sleep(0.8)
                return FakeResponse(
                    request.full_url,
                    {"status": "ok"},
                    content_type="application/json",
                )
            clock.sleep(timeout)
            raise urllib.error.URLError("injected timeout")

    child = stack.RunningChild(
        stack.ChildSpec("observer", ("python",)),
        StaticProcess(),
    )
    deps = stack.RuntimeDeps(
        clock=clock,
        sleep=clock.sleep,
        output=io.StringIO(),
        poll_interval_s=0.1,
    )

    with pytest.raises(stack.StackError, match="before timeout"):
        stack._wait_until_ready(
            "Observer",
            lambda timeout: stack._observer_readiness_check(
                config,
                _credentials(),
                opener=BudgetOpener(),
                timeout_s=timeout,
                clock=clock,
            ),
            (child,),
            timeout_s=1,
            stop_requested=lambda: False,
            deps=deps,
            redactor=stack._Redactor(),
        )

    assert clock.value == pytest.approx(1)
    assert timeouts == pytest.approx([1, 0.2])


def test_supervisor_starts_waits_and_cleans_up_in_boundary_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path / "state")
    prepared = stack.PreparedStack(_paths(config.state_dir), _credentials(), -1)
    guard = FakeGuard()
    events: list[Any] = []

    monkeypatch.setattr(
        stack,
        "_prepare_state",
        lambda config, deps: prepared,
    )
    monkeypatch.setattr(stack, "_validate_private_regular", lambda path, label: None)

    def launch(spec, prepared, *, registry, deps, redactor):  # noqa: ANN001
        del prepared, deps, redactor
        events.append(("start", spec.name))
        child = stack.RunningChild(spec, StaticProcess())
        registry.append(child)
        return child

    monkeypatch.setattr(stack, "_launch_child", launch)

    def wait(label, check, children, **kwargs):  # noqa: ANN001
        del check, kwargs
        events.append(("wait", label, tuple(child.spec.name for child in children)))

    monkeypatch.setattr(stack, "_wait_until_ready", wait)
    monkeypatch.setattr(
        stack,
        "_display_ready_message",
        lambda config, paths, **kwargs: events.append(("ready",)),
    )
    monkeypatch.setattr(
        stack,
        "_monitor_children",
        lambda children, **kwargs: (
            _assert_guard_open(guard)
            or events.append(("monitor", tuple(child.spec.name for child in children)))
            or 0
        ),
    )
    monkeypatch.setattr(
        stack,
        "_shutdown_children",
        lambda children, **kwargs: (
            events.append(("shutdown", tuple(child.spec.name for child in reversed(children))))
            or True
        ),
    )

    assert (
        stack._run_supervisor(
            config,
            deps=stack.RuntimeDeps(
                port_checker=lambda host, port: True,
                operator_ipv6_guard_factory=lambda port: guard,
                output=io.StringIO(),
            ),
        )
        == 0
    )
    assert events == [
        ("start", "observer"),
        ("wait", "Observer", ("observer",)),
        ("start", "target"),
        ("wait", "Target", ("observer", "target")),
        ("start", "operator"),
        ("wait", "Operator", ("observer", "target", "operator")),
        ("ready",),
        ("monitor", ("observer", "target", "operator")),
        ("shutdown", ("operator", "target", "observer")),
    ]
    assert guard.closed is True


@pytest.mark.parametrize(
    ("failed_stage", "started"),
    [
        ("Observer", ("observer",)),
        ("Target", ("observer", "target")),
        ("Operator", ("observer", "target", "operator")),
    ],
)
def test_each_startup_stage_failure_returns_two_and_cleans_started_children(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed_stage: str,
    started: tuple[str, ...],
) -> None:
    config = _config(tmp_path / failed_stage.casefold())
    prepared = stack.PreparedStack(_paths(config.state_dir), _credentials(), -1)
    guard = FakeGuard()
    launched: list[str] = []
    cleaned: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        stack,
        "_prepare_state",
        lambda config, deps: prepared,
    )
    monkeypatch.setattr(stack, "_validate_private_regular", lambda path, label: None)

    def launch(spec, prepared, *, registry, deps, redactor):  # noqa: ANN001
        del prepared, deps, redactor
        launched.append(spec.name)
        child = stack.RunningChild(spec, StaticProcess())
        registry.append(child)
        return child

    def wait(label, check, children, **kwargs):  # noqa: ANN001
        del check, children, kwargs
        if label == failed_stage:
            raise stack.StackError(f"{label} injected failure")

    monkeypatch.setattr(stack, "_launch_child", launch)
    monkeypatch.setattr(stack, "_wait_until_ready", wait)
    monkeypatch.setattr(
        stack,
        "_shutdown_children",
        lambda children, **kwargs: (
            cleaned.append(tuple(child.spec.name for child in reversed(children))) or True
        ),
    )

    assert (
        stack._run_supervisor(
            config,
            deps=stack.RuntimeDeps(
                port_checker=lambda host, port: True,
                operator_ipv6_guard_factory=lambda port: guard,
                output=io.StringIO(),
            ),
        )
        == 2
    )
    assert tuple(launched) == started
    assert cleaned == [tuple(reversed(started))]
    assert guard.closed is True


class EscalatingProcess(StaticProcess):
    def __init__(self, name: str) -> None:
        super().__init__()
        self.name = name
        self.wait_timeouts: list[float] = []

    def wait(self, timeout: float) -> int:
        self.wait_timeouts.append(timeout)
        if len(self.wait_timeouts) < 3:
            raise subprocess.TimeoutExpired(self.name, timeout)
        self.status = -signal.SIGKILL
        return self.status


def test_default_signal_sender_targets_the_child_process_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[int, int]] = []

    class Process:
        pid = 4321

        def send_signal(self, signum: int) -> None:
            raise AssertionError(f"leader-only signal must not be used: {signum}")

    monkeypatch.setattr(
        stack.os,
        "killpg",
        lambda process_group, signum: calls.append((process_group, signum)),
    )

    stack._default_signal_sender(Process(), signal.SIGTERM)

    assert calls == [(4321, signal.SIGTERM)]


def test_stop_child_escalates_against_descendants_after_leader_exit() -> None:
    class ExitedLeader(StaticProcess):
        def __init__(self) -> None:
            super().__init__(status=0)

        def wait(self, timeout: float) -> int:
            del timeout
            return 0

    process = ExitedLeader()
    group = {"alive": True}
    signals: list[int] = []

    def signal_group(_process: Any, signum: int) -> None:
        signals.append(signum)
        if signum == signal.SIGKILL:
            group["alive"] = False

    stopped = stack._stop_child(
        stack.RunningChild(stack.ChildSpec("worker", ("python",)), process),
        deps=stack.RuntimeDeps(
            output=io.StringIO(),
            signal_sender=signal_group,
            process_group_alive=lambda _process: group["alive"],
            sigint_timeout_s=0,
            sigterm_timeout_s=0,
            sigkill_timeout_s=0,
        ),
        redactor=stack._Redactor(),
    )

    assert stopped is True
    assert signals == [signal.SIGINT, signal.SIGTERM, signal.SIGKILL]


def test_verified_dead_child_record_is_never_reprobed_after_pid_reuse() -> None:
    process = StaticProcess(status=0)
    child = stack.RunningChild(stack.ChildSpec("worker", ("python",)), process)
    probes = iter((False, True))
    probe_calls = 0
    signals: list[int] = []

    def group_alive(_process: Any) -> bool:
        nonlocal probe_calls
        probe_calls += 1
        return next(probes)

    deps = stack.RuntimeDeps(
        output=io.StringIO(),
        process_group_alive=group_alive,
        signal_sender=lambda _process, signum: signals.append(signum),
    )

    assert stack._stop_child(child, deps=deps, redactor=stack._Redactor()) is True
    assert child.process_group_retired is True
    assert probe_calls == 1

    # Simulate the OS assigning the historical numeric PID/PGID to an
    # unrelated process before the supervisor revisits its registry.
    assert stack._stop_child(child, deps=deps, redactor=stack._Redactor()) is True
    assert probe_calls == 1
    assert signals == []


def test_successful_group_wait_seals_record_without_a_second_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = StaticProcess(status=0)
    child = stack.RunningChild(stack.ChildSpec("worker", ("python",)), process)
    probe_calls = 0
    signals: list[int] = []

    def group_alive(_process: Any) -> bool:
        nonlocal probe_calls
        probe_calls += 1
        return True

    monkeypatch.setattr(stack, "_wait_for_process_group", lambda *args, **kwargs: True)
    deps = stack.RuntimeDeps(
        output=io.StringIO(),
        process_group_alive=group_alive,
        signal_sender=lambda _process, signum: signals.append(signum),
    )

    assert stack._stop_child(child, deps=deps, redactor=stack._Redactor()) is True
    assert child.process_group_retired is True
    # One ownership probe before cleanup and one immediately before signaling;
    # no post-wait lookup may reinterpret a reused numeric PGID.
    assert probe_calls == 2
    assert signals == [signal.SIGINT]


def test_shutdown_escalates_signals_in_reverse_service_order() -> None:
    processes = {name: EscalatingProcess(name) for name in ("observer", "target", "operator")}
    children = [
        stack.RunningChild(stack.ChildSpec(name, ("python",)), process)
        for name, process in processes.items()
    ]
    signals: list[tuple[str, int]] = []
    deps = stack.RuntimeDeps(
        output=io.StringIO(),
        signal_sender=lambda process, signum: signals.append((process.name, signum)),
    )

    assert (
        stack._shutdown_children(
            children,
            deps=deps,
            redactor=stack._Redactor(),
        )
        is True
    )

    assert signals == [
        ("operator", signal.SIGINT),
        ("operator", signal.SIGTERM),
        ("operator", signal.SIGKILL),
        ("target", signal.SIGINT),
        ("target", signal.SIGTERM),
        ("target", signal.SIGKILL),
        ("observer", signal.SIGINT),
        ("observer", signal.SIGTERM),
        ("observer", signal.SIGKILL),
    ]
    assert all(process.wait_timeouts == [5.0, 2.0, 1.0] for process in processes.values())


def test_shutdown_reports_a_live_child_and_logging_failure_never_blocks_signals() -> None:
    class NeverExits(StaticProcess):
        def wait(self, timeout: float) -> int:
            raise subprocess.TimeoutExpired("never-exits", timeout)

    class BrokenOutput:
        def write(self, value: str) -> int:
            del value
            raise BrokenPipeError("injected closed pipe")

        def flush(self) -> None:
            raise BrokenPipeError("injected closed pipe")

    process = NeverExits()
    child = stack.RunningChild(
        stack.ChildSpec("operator", ("python",)),
        process,
    )
    signals: list[int] = []

    def flaky_signal_sender(process: Any, signum: int) -> None:
        del process
        signals.append(signum)
        if signum == signal.SIGINT:
            raise OSError("injected signal failure")

    stopped = stack._shutdown_children(
        [child],
        deps=stack.RuntimeDeps(
            output=BrokenOutput(),  # type: ignore[arg-type]
            signal_sender=flaky_signal_sender,
            sigint_timeout_s=0,
            sigterm_timeout_s=0,
            sigkill_timeout_s=0,
        ),
        redactor=stack._Redactor(),
    )

    assert stopped is False
    assert process.poll() is None
    assert signals == [signal.SIGINT, signal.SIGTERM, signal.SIGKILL]


def test_supervisor_does_not_wait_for_browser_and_fails_if_cleanup_is_incomplete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path / "browser", open_browser=True)
    prepared = stack.PreparedStack(_paths(config.state_dir), _credentials(), -1)
    browser_entered = threading.Event()
    release_browser = threading.Event()

    monkeypatch.setattr(
        stack,
        "_prepare_state",
        lambda config, deps: prepared,
    )
    monkeypatch.setattr(stack, "_validate_private_regular", lambda path, label: None)
    monkeypatch.setattr(
        stack,
        "_launch_child",
        lambda spec, prepared, **kwargs: stack.RunningChild(spec, StaticProcess()),
    )
    monkeypatch.setattr(stack, "_wait_until_ready", lambda *args, **kwargs: None)
    monkeypatch.setattr(stack, "_display_ready_message", lambda *args, **kwargs: None)
    monkeypatch.setattr(stack, "_monitor_children", lambda *args, **kwargs: 0)
    monkeypatch.setattr(stack, "_shutdown_children", lambda *args, **kwargs: False)

    def blocking_browser_open(url: str) -> bool:
        del url
        browser_entered.set()
        release_browser.wait()
        return True

    results: list[int] = []

    def run_supervisor() -> None:
        results.append(
            stack._run_supervisor(
                config,
                deps=stack.RuntimeDeps(
                    browser_open=blocking_browser_open,
                    output=io.StringIO(),
                    port_checker=lambda host, port: True,
                    operator_ipv6_guard_factory=_no_ipv6_guard,
                ),
            )
        )

    runner = threading.Thread(target=run_supervisor)
    try:
        runner.start()
        assert browser_entered.wait(timeout=1)
        runner.join(timeout=1)
        assert not runner.is_alive()
        assert results == [1]
    finally:
        release_browser.set()
        runner.join(timeout=1)


def test_observer_exit_degrades_but_target_or_operator_exit_fails() -> None:
    output = io.StringIO()
    stop_calls = 0

    def stop_after_warning() -> bool:
        nonlocal stop_calls
        stop_calls += 1
        return stop_calls > 1

    children = tuple(
        stack.RunningChild(stack.ChildSpec(name, ("python",)), StaticProcess(status))
        for name, status in (
            ("observer", 9),
            ("target", None),
            ("operator", None),
        )
    )
    result = stack._monitor_children(
        children,  # type: ignore[arg-type]
        stop_requested=stop_after_warning,
        deps=stack.RuntimeDeps(output=output, sleep=lambda seconds: None),
        redactor=stack._Redactor(),
    )
    assert result == 0
    assert "live telemetry is unavailable" in output.getvalue()

    for failed_name in ("target", "operator"):
        failed = tuple(
            stack.RunningChild(
                stack.ChildSpec(name, ("python",)),
                StaticProcess(4 if name == failed_name else None),
            )
            for name in ("observer", "target", "operator")
        )
        assert (
            stack._monitor_children(
                failed,  # type: ignore[arg-type]
                stop_requested=lambda: False,
                deps=stack.RuntimeDeps(output=io.StringIO()),
                redactor=stack._Redactor(),
            )
            == 1
        )


def test_logs_are_prefixed_and_stack_credentials_are_redacted() -> None:
    output = io.StringIO()
    deps = stack.RuntimeDeps(output=output)
    redactor = stack._Redactor(_credentials().values())

    stack._write_log(
        deps,
        f"credential={TARGET_TOKEN}\nforged",
        redactor=redactor,
        prefix="target",
    )
    stack._pump_output(
        "observer",
        io.StringIO(f"first {READER_TOKEN}\nsecond\n"),
        deps=deps,
        redactor=redactor,
    )

    rendered = output.getvalue()
    assert TARGET_TOKEN not in rendered
    assert READER_TOKEN not in rendered
    assert "[target] credential=[REDACTED]\\nforged" in rendered
    assert "[observer] first [REDACTED]" in rendered
    assert "[observer] second" in rendered


def test_child_output_filter_failure_never_falls_back_to_private_text() -> None:
    output = io.StringIO()

    def broken_filter(value: str) -> str:
        del value
        raise RuntimeError("injected redaction failure")

    stack._pump_output(
        "worker",
        io.StringIO("/private/model secret-worker-output\n"),
        deps=stack.RuntimeDeps(output=output),
        redactor=stack._Redactor(),
        output_filter=broken_filter,
    )

    rendered = output.getvalue()
    assert "/private/model" not in rendered
    assert "secret-worker-output" not in rendered
    assert "<child-output-redaction-failed>" in rendered


def test_composition_root_never_imports_service_implementations() -> None:
    source = Path(stack.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imports.append(node.module)

    forbidden = ("lab.target", "lab.observer", "lab.operator")
    assert not [
        name
        for name in imports
        if any(name == prefix or name.startswith(f"{prefix}.") for prefix in forbidden)
    ]
    assert "lab.shared.protocol" in imports
