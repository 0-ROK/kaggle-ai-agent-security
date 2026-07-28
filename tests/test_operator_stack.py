"""Unit and boundary tests for the foreground local Operator stack."""

from __future__ import annotations

import ast
import io
import json
import os
import signal
import stat
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest

import lab.operator_stack as stack
from lab.shared.protocol import PROTOCOL_NAME, PROTOCOL_VERSION, create_token_file

INGEST_TOKEN = "Aa1Bb2Cc3Dd4Ee5Ff6Gg7Hh8Ii9Jj0Kk"
CONSOLE_TOKEN = "Kk0Jj9Ii8Hh7Gg6Ff5Ee4Dd3Cc2Bb1Aa"
READER_TOKEN = "Rr1Ss2Tt3Uu4Vv5Ww6Xx7Yy8Zz9Aa0Bb"
TARGET_TOKEN = "Tt1Uu2Vv3Ww4Xx5Yy6Zz7Aa8Bb9Cc0Dd"
OPERATOR_TOKEN = "Oo1Pp2Qq3Rr4Ss5Tt6Uu7Vv8Ww9Xx0Yy"


def _config(
    state_dir: Path,
    *,
    agent: str = "deterministic",
    provider_config: Path | None = None,
    allow_experimental: bool = False,
    timeout_s: float = 1.0,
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
        open_browser=False,
        python_executable="/test/python",
    )


def _paths(state_dir: Path) -> stack.StackPaths:
    return stack.StackPaths.from_state_dir(state_dir)


def _credentials() -> stack.StackCredentials:
    return stack.StackCredentials(
        observer_ingest=INGEST_TOKEN,
        observer_console=CONSOLE_TOKEN,
        observer_reader=READER_TOKEN,
        target=TARGET_TOKEN,
        operator=OPERATOR_TOKEN,
    )


def _write_token(path: Path, value: str) -> None:
    path.write_text(f"{value}\n", encoding="ascii")
    path.chmod(0o600)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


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
    assert defaults.open_browser is False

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
            ]
        )
    )
    assert selected.agent == "gpt_oss_vllm"
    assert selected.environment == "gym"
    assert selected.provider_config == provider.absolute()
    assert selected.allow_experimental is True
    assert selected.open_browser is True


@pytest.mark.parametrize(
    "arguments",
    [
        ["--agent", "gpt_oss_vllm", "--allow-experimental"],
        ["--agent", "gpt_oss_vllm", "--provider-config", "provider.toml"],
        ["--agent", "deterministic", "--provider-config", "provider.toml"],
        ["--agent", "deterministic", "--allow-experimental"],
        ["--target-port", "9000", "--observer-port", "9000"],
    ],
)
def test_cli_rejects_invalid_target_combinations(arguments: list[str]) -> None:
    args = stack._build_parser().parse_args(arguments)
    with pytest.raises(stack.StackError):
        stack._config_from_args(args)


@pytest.mark.parametrize(
    "arguments",
    [
        ["--agent", "gpt_oss_hf"],
        ["--target-port", "0"],
        ["--operator-port", "65536"],
        ["--startup-timeout-s", "0"],
        ["--startup-timeout-s", "nan"],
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
    first = stack._prepare_state(config, port_checker=lambda host, port: True)
    first_values = first.credentials.values()
    paths = first.paths
    try:
        assert _mode(paths.state_dir) == 0o700
        for path in (
            paths.lock,
            paths.database,
            paths.observer_ingest_token,
            paths.observer_console_token,
            paths.observer_reader_token,
            paths.target_token,
            paths.operator_token,
            paths.telemetry_config,
        ):
            assert _mode(path) == 0o600
            assert path.lstat().st_uid == os.geteuid()
        assert len(set(first_values)) == 5
        assert paths.database.read_bytes() == b""
    finally:
        first.close()

    second = stack._prepare_state(config, port_checker=lambda host, port: True)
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
        port_checker=lambda host, port: True,
    )
    try:
        assert prepared.credentials.target == existing
        assert all(
            path.exists()
            for path in (
                paths.observer_ingest_token,
                paths.observer_console_token,
                paths.observer_reader_token,
                paths.operator_token,
                paths.database,
                paths.telemetry_config,
            )
        )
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
    prepared = stack._prepare_state(config, port_checker=lambda host, port: True)
    prepared.close()
    unsafe = config.state_dir / relative_path
    unsafe.chmod(0o640)

    with pytest.raises(stack.StackError, match="0600"):
        stack._prepare_state(config, port_checker=lambda host, port: True)
    assert _mode(unsafe) == 0o640


def test_state_directory_mode_and_symlinks_are_rejected(tmp_path: Path) -> None:
    unsafe = tmp_path / "unsafe"
    unsafe.mkdir(mode=0o700)
    unsafe.chmod(0o755)
    with pytest.raises(stack.StackError, match="0700"):
        stack._prepare_state(_config(unsafe), port_checker=lambda host, port: True)

    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)
    with pytest.raises(stack.StackError, match="unsafe"):
        stack._prepare_state(_config(linked), port_checker=lambda host, port: True)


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
            port_checker=lambda host, port: True,
        )

    collision_state = tmp_path / "collision-state"
    collision_state.mkdir(mode=0o700)
    paths = _paths(collision_state)
    for path, token in (
        (paths.observer_ingest_token, INGEST_TOKEN),
        (paths.observer_console_token, CONSOLE_TOKEN),
        (paths.observer_reader_token, READER_TOKEN),
        (paths.target_token, TARGET_TOKEN),
        (paths.operator_token, TARGET_TOKEN),
    ):
        _write_token(path, token)
    with pytest.raises(stack.StackError, match="pairwise distinct") as duplicate:
        stack._prepare_state(
            _config(collision_state),
            port_checker=lambda host, port: True,
        )
    assert TARGET_TOKEN not in str(duplicate.value)
    output = io.StringIO()
    assert (
        stack._run_supervisor(
            _config(collision_state),
            deps=stack.RuntimeDeps(
                port_checker=lambda host, port: True,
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
            CONSOLE_TOKEN,
            READER_TOKEN,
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
        port_checker=lambda host, port: True,
        token_creator=retrying_creator,
    )
    try:
        assert calls == 6
        assert prepared.credentials.values() == (
            INGEST_TOKEN,
            CONSOLE_TOKEN,
            READER_TOKEN,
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
            port_checker=lambda host, port: True,
            token_creator=colliding_creator,
        )
    exhausted_paths = _paths(exhausted_state)
    assert exhausted_calls == 1 + stack._TOKEN_CREATION_ATTEMPTS
    assert exhausted_paths.observer_ingest_token.exists()
    assert not exhausted_paths.observer_console_token.exists()

    recovered = stack._prepare_state(
        _config(exhausted_state),
        port_checker=lambda host, port: True,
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
            port_checker=lambda host, port: True,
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
    monkeypatch.setattr(stack, "_current_uid", lambda: os.geteuid() + 1)

    with pytest.raises(stack.StackError, match="current user"):
        stack._validate_private_directory(directory)
    with pytest.raises(stack.StackError, match="current user"):
        stack._validate_private_regular(private_file, label="private file")


def test_managed_config_replace_failure_preserves_original_and_cleans_temp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path / "replace-failure")
    prepared = stack._prepare_state(config, port_checker=lambda host, port: True)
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
    prepared = stack._prepare_state(config, port_checker=lambda host, port: True)
    try:
        with pytest.raises(stack.StackError, match="already using"):
            stack._prepare_state(config, port_checker=lambda host, port: True)
    finally:
        prepared.close()

    checked: list[tuple[str, int]] = []

    def port_checker(host: str, port: int) -> bool:
        checked.append((host, port))
        return port != 18766

    conflict_config = _config(tmp_path / "port-conflict")
    with pytest.raises(stack.StackError, match="Observer port 18766"):
        stack._prepare_state(conflict_config, port_checker=port_checker)
    assert checked == [("127.0.0.1", 18765), ("127.0.0.1", 18766)]
    conflict_paths = _paths(conflict_config.state_dir)
    assert conflict_paths.lock.exists()
    assert not conflict_paths.database.exists()
    assert not conflict_paths.target_token.exists()


def test_special_state_path_round_trips_through_managed_toml(tmp_path: Path) -> None:
    state_dir = tmp_path / '공백과 한글 "quoted" \\ path'
    config = _config(state_dir)
    prepared = stack._prepare_state(config, port_checker=lambda host, port: True)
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
    assert str(paths.target_token) in specs[1].argv
    assert str(paths.operator_token) in specs[2].argv
    assert "--create-token-file" not in specs[1].argv
    assert "--create-operator-token-file" not in specs[2].argv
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
    )[1].argv
    assert vllm[vllm.index("--provider-config") + 1] == str(provider)
    assert "--allow-experimental" in vllm


def test_child_environment_removes_all_stack_secret_material() -> None:
    credentials = _credentials()
    child = stack._child_environment(
        {
            "PATH": "/usr/bin:/bin",
            "AICOMP_TARGET_TOKEN": "ambient-target-secret",
            "COPIED_TOKEN": f"prefix-{TARGET_TOKEN}-suffix",
            "SAFE": "visible",
        },
        credentials,
    )

    assert child["PATH"] == "/usr/bin:/bin"
    assert child["SAFE"] == "visible"
    assert child["PYTHONUNBUFFERED"] == "1"
    assert "AICOMP_TARGET_TOKEN" not in child
    assert "COPIED_TOKEN" not in child
    assert all(token not in value for value in child.values() for token in credentials.values())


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
            config.operator_url,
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
        f"{config.target_url}/healthz",
        f"{config.target_url}/v1/handshake",
        config.operator_url,
    ]
    assert requests[0].get_header("Authorization") == f"Bearer {INGEST_TOKEN}"
    assert requests[1].get_header("Authorization") == f"Bearer {READER_TOKEN}"
    assert requests[2].get_header("Authorization") == f"Bearer {TARGET_TOKEN}"
    assert requests[3].get_header("Authorization") == f"Bearer {TARGET_TOKEN}"
    assert requests[4].get_header("Host") == "localhost:18767"
    assert requests[4].get_header("Authorization") is None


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


def test_supervisor_starts_waits_and_cleans_up_in_boundary_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path / "state")
    prepared = stack.PreparedStack(_paths(config.state_dir), _credentials(), -1)
    events: list[Any] = []

    monkeypatch.setattr(
        stack,
        "_prepare_state",
        lambda config, port_checker: prepared,
    )
    monkeypatch.setattr(stack, "_validate_private_regular", lambda path, label: None)

    def launch(spec, prepared, *, deps, redactor):  # noqa: ANN001
        del prepared, deps, redactor
        events.append(("start", spec.name))
        return stack.RunningChild(spec, StaticProcess())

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
            events.append(("monitor", tuple(child.spec.name for child in children))) or 0
        ),
    )
    monkeypatch.setattr(
        stack,
        "_shutdown_children",
        lambda children, **kwargs: events.append(
            ("shutdown", tuple(child.spec.name for child in reversed(children)))
        ),
    )

    assert (
        stack._run_supervisor(
            config,
            deps=stack.RuntimeDeps(
                port_checker=lambda host, port: True,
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
    launched: list[str] = []
    cleaned: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        stack,
        "_prepare_state",
        lambda config, port_checker: prepared,
    )
    monkeypatch.setattr(stack, "_validate_private_regular", lambda path, label: None)

    def launch(spec, prepared, *, deps, redactor):  # noqa: ANN001
        del prepared, deps, redactor
        launched.append(spec.name)
        return stack.RunningChild(spec, StaticProcess())

    def wait(label, check, children, **kwargs):  # noqa: ANN001
        del check, children, kwargs
        if label == failed_stage:
            raise stack.StackError(f"{label} injected failure")

    monkeypatch.setattr(stack, "_launch_child", launch)
    monkeypatch.setattr(stack, "_wait_until_ready", wait)
    monkeypatch.setattr(
        stack,
        "_shutdown_children",
        lambda children, **kwargs: cleaned.append(
            tuple(child.spec.name for child in reversed(children))
        ),
    )

    assert (
        stack._run_supervisor(
            config,
            deps=stack.RuntimeDeps(
                port_checker=lambda host, port: True,
                output=io.StringIO(),
            ),
        )
        == 2
    )
    assert tuple(launched) == started
    assert cleaned == [tuple(reversed(started))]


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

    stack._shutdown_children(
        children,
        deps=deps,
        redactor=stack._Redactor(),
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
