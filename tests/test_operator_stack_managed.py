"""Focused lifecycle and security contracts for the managed Operator stack."""

from __future__ import annotations

import io
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

import lab.operator_stack as stack
import lab.operator_stack_managed as managed
from lab.operator_stack_control import LifecycleCommand, TransitionStatus
from lab.operator_stack_profiles import (
    ModelProfile,
    ModelProfileRegistry,
    ProfileConfigurationError,
)

_INGEST_TOKEN = "Aa1Bb2Cc3Dd4Ee5Ff6Gg7Hh8Ii9Jj0Kk"
_READER_TOKEN = "Rr1Ss2Tt3Uu4Vv5Ww6Xx7Yy8Zz9Aa0Bb"
_ARCHIVE_TOKEN = "Cc2Dd3Ee4Ff5Gg6Hh7Ii8Jj9Kk0Ll1Mm"
_TARGET_TOKEN = "Tt1Uu2Vv3Ww4Xx5Yy6Zz7Aa8Bb9Cc0Dd"
_OPERATOR_TOKEN = "Oo1Pp2Qq3Rr4Ss5Tt6Uu7Vv8Ww9Xx0Yy"
_WORKER_TOKEN = "Ww1Xx2Yy3Zz4Aa5Bb6Cc7Dd8Ee9Ff0Gg"


def _credentials() -> stack.StackCredentials:
    return stack.StackCredentials(
        observer_ingest=_INGEST_TOKEN,
        observer_reader=_READER_TOKEN,
        observer_archive_reader=_ARCHIVE_TOKEN,
        target=_TARGET_TOKEN,
        operator=_OPERATOR_TOKEN,
    )


def _config(
    state_dir: Path,
    *,
    open_browser: bool = False,
) -> stack.StackConfig:
    return stack.StackConfig(
        state_dir=state_dir,
        agent="deterministic",
        environment="sandbox",
        provider_config=None,
        allow_experimental=False,
        target_port=28765,
        observer_port=28766,
        operator_port=28767,
        startup_timeout_s=1.0,
        open_browser=open_browser,
        target_timeout_s=42.0,
        python_executable="/test/python",
        model_profiles=state_dir / "profiles.toml",
    )


def _profile(
    identifier: str,
    *,
    environment: str,
    command: Any | None = None,
) -> ModelProfile:
    return ModelProfile(
        id=identifier,
        label=identifier.title(),
        agent="deterministic" if command is None else "gpt_oss_vllm",
        environment=environment,
        managed_worker=command is not None,
        qualification="built_in" if command is None else "fidelity",
        provider=(
            None
            if command is None
            else {
                "provider": "vllm_metal",
                "model_id": "openai/gpt-oss-20b",
                "served_model_name": "served-model",
            }
        ),
        worker_endpoint=None if command is None else "http://127.0.0.1:28000",
        served_model_name=None if command is None else "served-model",
        worker_command=command,
    )


def _registry(*profiles: ModelProfile) -> ModelProfileRegistry:
    return ModelProfileRegistry(
        default_profile=profiles[0].id,
        profiles=profiles,
        switching_enabled=True,
    )


def _manifest(profile: ModelProfile, fingerprint_character: str) -> dict[str, Any]:
    return {
        "schema_version": 3,
        "agent_alias": profile.agent,
        "backend_alias": (
            "deterministic_rules" if profile.agent == "deterministic" else "vllm_metal"
        ),
        "env_selection": profile.environment,
        "provider": profile.provider,
        "config_fingerprint": "sha256:" + fingerprint_character * 64,
    }


class _StaticProcess:
    stdout = None

    def __init__(self, return_code: int | None = None) -> None:
        self.return_code = return_code

    def poll(self) -> int | None:
        return self.return_code


class _Guard:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


@dataclass(frozen=True)
class _WorkerCommand:
    argv: tuple[str, ...]
    environment: dict[str, str]


def test_missing_default_registry_fails_before_ports_state_or_children(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = stack.StackConfig(
        state_dir=tmp_path / "state",
        agent="deterministic",
        environment="sandbox",
        provider_config=None,
        allow_experimental=False,
        target_port=28765,
        observer_port=28766,
        operator_port=28767,
        startup_timeout_s=1.0,
        open_browser=True,
        model_profiles=stack.DEFAULT_MODEL_PROFILES_PATH,
    )
    side_effects: list[str] = []
    output = io.StringIO()

    def fail_registry(*_args: Any, **_kwargs: Any) -> ModelProfileRegistry:
        raise ProfileConfigurationError("model profile registry is unavailable or unsafe")

    monkeypatch.setattr(stack, "load_model_profile_registry", fail_registry)
    monkeypatch.setattr(
        stack,
        "_prepare_state",
        lambda *_args, **_kwargs: side_effects.append("state"),
    )

    result = managed.run_managed_supervisor(
        config,
        deps=stack.RuntimeDeps(
            operator_ipv6_guard_factory=lambda _port: side_effects.append("port"),
            browser_open=lambda _url: side_effects.append("browser") or True,
            output=output,
        ),
    )

    assert result == 2
    assert side_effects == []
    rendered = output.getvalue()
    assert "model profile registry is unavailable or unsafe" in rendered
    assert "aicomp-model-profiles/model-profiles.toml" in rendered
    assert "docs/local-operator-stack.md" in rendered
    assert "--fixed-model" in rendered


@pytest.mark.parametrize(
    "exposed_secret",
    [_WORKER_TOKEN, _TARGET_TOKEN, "Ss1Ee2Cc3Rr4Ee5Tt6Aa7Bb8Cc9Dd0Ee"],
)
def test_worker_credential_is_rejected_if_it_would_appear_in_process_argv(
    exposed_secret: str,
) -> None:
    command = _WorkerCommand(
        argv=("worker", "serve", "--unsafe-value", exposed_secret),
        environment={
            "VLLM_API_KEY": _WORKER_TOKEN,
            "SECONDARY_SECRET": "Ss1Ee2Cc3Rr4Ee5Tt6Aa7Bb8Cc9Dd0Ee",
        },
    )
    registry = _registry(_profile("worker", environment="sandbox", command=command))

    with pytest.raises(stack.StackError, match="argv contains credential"):
        managed._profile_runtimes(registry, _credentials())


def test_worker_runtime_retains_every_sensitive_environment_value_for_log_redaction() -> None:
    secondary = "Ss1Ee2Cc3Rr4Ee5Tt6Aa7Bb8Cc9Dd0Ee"
    command = _WorkerCommand(
        argv=("worker", "serve"),
        environment={
            "VLLM_API_KEY": _WORKER_TOKEN,
            "SECONDARY_SECRET": secondary,
            "PUBLIC_SETTING": "enabled",
        },
    )

    runtime = managed._profile_runtimes(
        _registry(_profile("worker", environment="sandbox", command=command)),
        _credentials(),
    )["worker"]

    assert set(runtime.sensitive_values) == {_WORKER_TOKEN, secondary}


def test_operator_control_descriptor_and_worker_environment_cross_only_popen_boundary(
    tmp_path: Path,
) -> None:
    supervisor_socket, operator_socket = socket.socketpair()
    captured: dict[str, Any] = {}

    def popen(argv: list[str], **kwargs: Any) -> _StaticProcess:
        captured["argv"] = argv
        captured.update(kwargs)
        return _StaticProcess()

    config = _config(tmp_path)
    paths = stack.StackPaths.from_state_dir(tmp_path)
    prepared = stack.PreparedStack(paths, _credentials(), -1)
    spec = stack._operator_spec(
        config,
        paths,
        control_fd=operator_socket.fileno(),
    )
    try:
        child = stack._launch_child(
            stack.ChildSpec(
                spec.name,
                spec.argv,
                environment=(("MODEL_SAFE_SETTING", "enabled"),),
                pass_fds=spec.pass_fds,
            ),
            prepared,
            registry=[],
            deps=stack.RuntimeDeps(
                popen_factory=popen,
                environ={
                    "PATH": "/usr/bin:/bin",
                    "COPIED_SECRET": f"prefix-{_TARGET_TOKEN}-suffix",
                },
                output=io.StringIO(),
            ),
            redactor=stack._Redactor(prepared.credentials.values()),
        )
    finally:
        supervisor_socket.close()
        operator_socket.close()

    assert child.spec.name == "operator"
    assert captured["pass_fds"] == spec.pass_fds
    assert spec.pass_fds == (int(spec.argv[spec.argv.index("--model-control-fd") + 1]),)
    assert captured["close_fds"] is True
    assert captured["start_new_session"] is True
    assert captured["env"]["MODEL_SAFE_SETTING"] == "enabled"
    assert captured["env"]["PYTHONUNBUFFERED"] == "1"
    assert "COPIED_SECRET" not in captured["env"]
    command_text = "\n".join(captured["argv"])
    assert all(secret not in command_text for secret in prepared.credentials.values())


def test_managed_supervisor_opens_only_unified_operator_page_and_redacts_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _profile("rules-a", environment="sandbox")
    second = _profile("rules-b", environment="gym")
    registry = _registry(first, second)
    config = _config(tmp_path, open_browser=True)
    prepared = stack.PreparedStack(
        stack.StackPaths.from_state_dir(tmp_path),
        _credentials(),
        -1,
    )
    guard = _Guard()
    output = io.StringIO()
    opened = threading.Event()
    opened_urls: list[str] = []
    launched: list[stack.ChildSpec] = []
    shutdown: list[tuple[str, ...]] = []

    monkeypatch.setattr(stack, "_load_profile_registry", lambda _config: registry)
    monkeypatch.setattr(stack, "_prepare_state", lambda _config, *, deps: prepared)

    def launch(
        spec: stack.ChildSpec,
        _prepared: stack.PreparedStack,
        *,
        registry: list[stack.RunningChild],
        **_kwargs: Any,
    ) -> stack.RunningChild:
        child = stack.RunningChild(spec, _StaticProcess())
        registry.append(child)
        launched.append(spec)
        return child

    monkeypatch.setattr(stack, "_launch_child", launch)
    monkeypatch.setattr(stack, "_wait_until_ready", lambda *_args, **_kwargs: None)

    def launch_bundle(
        runtime: managed._ProfileRuntime,
        *,
        generation: int,
        children: list[stack.RunningChild],
        **_kwargs: Any,
    ) -> managed._TargetBundle:
        spec = stack.ChildSpec("target", ("/test/python", "-m", "lab.target"))
        target = stack.RunningChild(spec, _StaticProcess())
        children.append(target)
        launched.append(spec)
        return managed._TargetBundle(
            runtime,
            target,
            None,
            _manifest(runtime.profile, "a"),
            generation,
        )

    monkeypatch.setattr(managed, "_launch_bundle", launch_bundle)

    def monitor_after_switch(
        *_args: Any,
        children: list[stack.RunningChild],
        **_kwargs: Any,
    ) -> int:
        # Model handoff appends the replacement bundle after the already
        # running Operator in the historical registry.
        children.extend(
            (
                stack.RunningChild(
                    stack.ChildSpec("worker-replacement", ("/test/worker",)),
                    _StaticProcess(),
                ),
                stack.RunningChild(
                    stack.ChildSpec("target-replacement", ("/test/target",)),
                    _StaticProcess(),
                ),
            )
        )
        return 0

    monkeypatch.setattr(managed, "_monitor_managed", monitor_after_switch)
    monkeypatch.setattr(
        stack,
        "_shutdown_children",
        lambda children, **_kwargs: (
            shutdown.append(tuple(child.spec.name for child in reversed(children))) or True
        ),
    )

    def browser_open(url: str) -> bool:
        opened_urls.append(url)
        opened.set()
        return True

    result = managed.run_managed_supervisor(
        config,
        deps=stack.RuntimeDeps(
            browser_open=browser_open,
            operator_ipv6_guard_factory=lambda _port: guard,
            output=output,
        ),
    )

    assert result == 0
    assert opened.wait(timeout=1)
    assert opened_urls == [config.operator_url]
    assert [spec.name for spec in launched] == ["observer", "target", "operator"]
    operator_spec = launched[-1]
    assert operator_spec.pass_fds
    assert "--model-control-fd" in operator_spec.argv
    assert shutdown == [
        (
            "operator",
            "target-replacement",
            "worker-replacement",
            "target",
            "observer",
        )
    ]
    assert guard.closed is True
    rendered = output.getvalue()
    assert f"Operator UI: {config.operator_url}" in rendered
    assert config.observer_url not in rendered
    assert all(secret not in rendered for secret in prepared.credentials.values())


class _RecordingState:
    def __init__(self) -> None:
        self.phases: list[tuple[str, dict[str, Any]]] = []
        self.failures: list[dict[str, Any]] = []

    def set_phase(self, _operation_id: str, phase: Any, **kwargs: Any) -> None:
        self.phases.append((str(phase.value), kwargs))

    def complete_failure(self, _operation_id: str, **kwargs: Any) -> None:
        self.failures.append(kwargs)


def _bundle(
    runtime: managed._ProfileRuntime,
    *,
    generation: int,
    fingerprint_character: str,
) -> managed._TargetBundle:
    return managed._TargetBundle(
        runtime,
        stack.RunningChild(stack.ChildSpec("target", ("python",)), _StaticProcess()),
        None,
        _manifest(runtime.profile, fingerprint_character),
        generation,
    )


def _retirement_waiter(
    begin: LifecycleCommand,
) -> Callable[..., LifecycleCommand]:
    retirement_ready = LifecycleCommand(
        method="transition.retirement_ready",
        operation_id=begin.operation_id,
        generation=begin.generation,
    )
    retired = LifecycleCommand(
        method="transition.retired",
        operation_id=begin.operation_id,
        generation=begin.generation,
    )

    def wait(*_args: Any, methods: set[str], **_kwargs: Any) -> LifecycleCommand:
        if "transition.retirement_ready" in methods:
            return retirement_ready
        if "transition.retired" in methods:
            return retired
        pytest.fail(f"unexpected lifecycle wait: {sorted(methods)}")

    return wait


def _managed_worker_runtime() -> managed._ProfileRuntime:
    profile = _profile(
        "worker",
        environment="sandbox",
        command=_WorkerCommand(
            argv=("worker", "serve"),
            environment={"VLLM_API_KEY": _WORKER_TOKEN},
        ),
    )
    return managed._profile_runtimes(_registry(profile), _credentials())[profile.id]


def test_launch_bundle_cleans_partial_worker_after_readiness_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _managed_worker_runtime()
    children: list[stack.RunningChild] = []
    stopped: list[str] = []
    released: list[int] = []

    def launch(
        spec: stack.ChildSpec,
        _prepared: stack.PreparedStack,
        *,
        registry: list[stack.RunningChild],
        **_kwargs: Any,
    ) -> stack.RunningChild:
        child = stack.RunningChild(spec, _StaticProcess())
        registry.append(child)
        return child

    def wait_until_ready(label: str, *_args: Any, **_kwargs: Any) -> None:
        if label == "Worker":
            raise stack.StackError("Worker did not become ready")

    monkeypatch.setattr(stack, "_launch_child", launch)
    monkeypatch.setattr(stack, "_wait_until_ready", wait_until_ready)
    monkeypatch.setattr(
        stack,
        "_stop_child",
        lambda child, **_kwargs: stopped.append(child.spec.name) or True,
    )
    monkeypatch.setattr(
        managed,
        "_wait_for_port_release",
        lambda _host, port, **_kwargs: released.append(port),
    )

    with pytest.raises(stack.StackError, match="Worker did not become ready"):
        managed._launch_bundle(
            runtime,
            generation=1,
            config=_config(tmp_path),
            prepared=stack.PreparedStack(
                stack.StackPaths.from_state_dir(tmp_path),
                _credentials(),
                -1,
            ),
            observer=stack.RunningChild(
                stack.ChildSpec("observer", ("python",)),
                _StaticProcess(),
            ),
            children=children,
            deps=stack.RuntimeDeps(
                port_checker=lambda _host, _port: True,
                output=io.StringIO(),
            ),
            redactor=stack._Redactor(),
            stop_requested=lambda: False,
        )

    assert [child.spec.name for child in children] == ["worker-worker"]
    assert stopped == ["worker-worker"]
    assert released == [28000]


def test_launch_bundle_cleans_target_then_worker_after_manifest_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _managed_worker_runtime()
    children: list[stack.RunningChild] = []
    stopped: list[str] = []
    released: list[int] = []

    def launch(
        spec: stack.ChildSpec,
        _prepared: stack.PreparedStack,
        *,
        registry: list[stack.RunningChild],
        **_kwargs: Any,
    ) -> stack.RunningChild:
        child = stack.RunningChild(spec, _StaticProcess())
        registry.append(child)
        return child

    monkeypatch.setattr(stack, "_launch_child", launch)
    monkeypatch.setattr(stack, "_wait_until_ready", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        managed,
        "_target_manifest",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            stack.StackError("Target manifest is unavailable")
        ),
    )
    monkeypatch.setattr(
        stack,
        "_stop_child",
        lambda child, **_kwargs: stopped.append(child.spec.name) or True,
    )
    monkeypatch.setattr(
        managed,
        "_wait_for_port_release",
        lambda _host, port, **_kwargs: released.append(port),
    )

    with pytest.raises(stack.StackError, match="Target manifest is unavailable"):
        managed._launch_bundle(
            runtime,
            generation=1,
            config=_config(tmp_path),
            prepared=stack.PreparedStack(
                stack.StackPaths.from_state_dir(tmp_path),
                _credentials(),
                -1,
            ),
            observer=stack.RunningChild(
                stack.ChildSpec("observer", ("python",)),
                _StaticProcess(),
            ),
            children=children,
            deps=stack.RuntimeDeps(
                port_checker=lambda _host, _port: True,
                output=io.StringIO(),
            ),
            redactor=stack._Redactor(),
            stop_requested=lambda: False,
        )

    assert [child.spec.name for child in children] == ["worker-worker", "target"]
    assert stopped == ["target", "worker-worker"]
    assert released == [_config(tmp_path).target_port, 28000]


@pytest.mark.parametrize("cleanup_failure", ["stop_failed", "port_not_released"])
def test_launch_bundle_surfaces_incomplete_partial_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cleanup_failure: str,
) -> None:
    profile = _profile("rules-a", environment="sandbox")
    runtime = managed._ProfileRuntime(profile, None, None)
    stopped: list[str] = []
    released: list[int] = []

    def launch(
        spec: stack.ChildSpec,
        _prepared: stack.PreparedStack,
        *,
        registry: list[stack.RunningChild],
        **_kwargs: Any,
    ) -> stack.RunningChild:
        child = stack.RunningChild(spec, _StaticProcess())
        registry.append(child)
        return child

    def stop(child: stack.RunningChild, **_kwargs: Any) -> bool:
        stopped.append(child.spec.name)
        return cleanup_failure != "stop_failed"

    def release(_host: str, port: int, **_kwargs: Any) -> None:
        released.append(port)
        if cleanup_failure == "port_not_released":
            raise stack.StackError("retired process did not release its endpoint")

    monkeypatch.setattr(stack, "_launch_child", launch)
    monkeypatch.setattr(stack, "_wait_until_ready", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        managed,
        "_target_manifest",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            stack.StackError("Target manifest is unavailable")
        ),
    )
    monkeypatch.setattr(stack, "_stop_child", stop)
    monkeypatch.setattr(managed, "_wait_for_port_release", release)

    with pytest.raises(
        managed._BundleCleanupError,
        match="candidate bundle cleanup did not complete",
    ) as failure:
        managed._launch_bundle(
            runtime,
            generation=1,
            config=_config(tmp_path),
            prepared=stack.PreparedStack(
                stack.StackPaths.from_state_dir(tmp_path),
                _credentials(),
                -1,
            ),
            observer=stack.RunningChild(
                stack.ChildSpec("observer", ("python",)),
                _StaticProcess(),
            ),
            children=[],
            deps=stack.RuntimeDeps(output=io.StringIO()),
            redactor=stack._Redactor(),
            stop_requested=lambda: False,
        )

    assert str(failure.value.transition_error) == "Target manifest is unavailable"
    assert stopped == ["target"]
    assert released == [_config(tmp_path).target_port]


def test_launch_bundle_marks_incomplete_launch_child_cleanup_as_fatal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _managed_worker_runtime()
    children: list[stack.RunningChild] = []

    def launch(
        spec: stack.ChildSpec,
        _prepared: stack.PreparedStack,
        *,
        registry: list[stack.RunningChild],
        **_kwargs: Any,
    ) -> stack.RunningChild:
        registry.append(stack.RunningChild(spec, _StaticProcess()))
        raise stack._ChildCleanupError("worker process cleanup did not complete")

    monkeypatch.setattr(stack, "_launch_child", launch)

    with pytest.raises(
        managed._BundleCleanupError,
        match="candidate bundle cleanup did not complete",
    ) as failure:
        managed._launch_bundle(
            runtime,
            generation=1,
            config=_config(tmp_path),
            prepared=stack.PreparedStack(
                stack.StackPaths.from_state_dir(tmp_path),
                _credentials(),
                -1,
            ),
            observer=stack.RunningChild(
                stack.ChildSpec("observer", ("python",)),
                _StaticProcess(),
            ),
            children=children,
            deps=stack.RuntimeDeps(
                port_checker=lambda _host, _port: True,
                output=io.StringIO(),
            ),
            redactor=stack._Redactor(),
            stop_requested=lambda: False,
        )

    assert isinstance(failure.value.transition_error, stack._ChildCleanupError)
    assert [child.spec.name for child in children] == ["worker-worker"]


@pytest.mark.parametrize("rollback_succeeds", [True, False])
def test_failed_candidate_restarts_previous_profile_or_marks_target_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rollback_succeeds: bool,
) -> None:
    first_profile = _profile("rules-a", environment="sandbox")
    second_profile = _profile("rules-b", environment="gym")
    first = managed._ProfileRuntime(first_profile, None, None)
    second = managed._ProfileRuntime(second_profile, None, None)
    active = _bundle(first, generation=1, fingerprint_character="a")
    begin = LifecycleCommand(
        method="transition.begin",
        operation_id="operation_1234567890abcdef",
        generation=1,
        params={"profile_id": second_profile.id},
    )
    state = _RecordingState()
    events: list[tuple[Any, ...]] = []

    monkeypatch.setattr(managed, "_wait_command", _retirement_waiter(begin))
    monkeypatch.setattr(stack, "_observer_readiness_check", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        managed,
        "_stop_bundle",
        lambda bundle, progress, **_kwargs: (
            setattr(progress, "target_stopped", True),
            events.append(("stop", bundle.runtime.profile.id)),
        ),
    )

    def launch(
        runtime: managed._ProfileRuntime,
        *,
        generation: int,
        **_kwargs: Any,
    ) -> managed._TargetBundle:
        events.append(("launch", runtime.profile.id, generation))
        if runtime.profile.id == second_profile.id:
            raise stack.StackError("Target manifest does not match selected profile")
        if not rollback_succeeds:
            raise stack.StackError("rollback Target failed")
        return _bundle(runtime, generation=generation, fingerprint_character="c")

    monkeypatch.setattr(managed, "_launch_bundle", launch)

    def activate(
        candidate: managed._TargetBundle,
        *,
        terminal: str,
        failure_code: str | None,
        **_kwargs: Any,
    ) -> managed._TargetBundle:
        events.append(
            (
                "activate",
                candidate.runtime.profile.id,
                terminal,
                failure_code,
            )
        )
        return candidate

    monkeypatch.setattr(managed, "_activate_bundle", activate)
    common = {
        "runtimes": {first_profile.id: first, second_profile.id: second},
        "state": state,
        "config": _config(tmp_path),
        "prepared": stack.PreparedStack(
            stack.StackPaths.from_state_dir(tmp_path),
            _credentials(),
            -1,
        ),
        "observer": stack.RunningChild(
            stack.ChildSpec("observer", ("python",)),
            _StaticProcess(),
        ),
        "operator": stack.RunningChild(
            stack.ChildSpec("operator", ("python",)),
            _StaticProcess(),
        ),
        "children": [],
        "deps": stack.RuntimeDeps(output=io.StringIO()),
        "redactor": stack._Redactor(),
        "stop_requested": lambda: False,
        "pump": object(),
    }

    if rollback_succeeds:
        restored = managed._run_transition(begin, active, **common)
        assert restored.runtime.profile.id == first_profile.id
        assert events == [
            ("stop", first_profile.id),
            ("launch", second_profile.id, 2),
            ("launch", first_profile.id, 3),
            (
                "activate",
                first_profile.id,
                "rollback",
                "target_manifest_mismatch",
            ),
        ]
        assert state.failures == []
    else:
        with pytest.raises(stack.StackError, match="transition and rollback failed"):
            managed._run_transition(begin, active, **common)
        assert events == [
            ("stop", first_profile.id),
            ("launch", second_profile.id, 2),
            ("launch", first_profile.id, 3),
        ]
        assert state.failures == [
            {
                "status": TransitionStatus.FAILED_UNAVAILABLE,
                "error_code": "target_manifest_mismatch",
                "rollback_code": "rollback_failed",
                "active_profile_id": None,
                "active_manifest": None,
                "target_available": False,
            }
        ]


def test_target_stop_followed_by_port_cleanup_failure_forces_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_profile = _profile("rules-a", environment="sandbox")
    second_profile = _profile("rules-b", environment="gym")
    first = managed._ProfileRuntime(first_profile, None, None)
    second = managed._ProfileRuntime(second_profile, None, None)
    active = _bundle(first, generation=1, fingerprint_character="a")
    begin = LifecycleCommand(
        method="transition.begin",
        operation_id="operation_1234567890abcdef",
        generation=1,
        params={"profile_id": second_profile.id},
    )
    state = _RecordingState()
    events: list[tuple[Any, ...]] = []

    monkeypatch.setattr(managed, "_wait_command", _retirement_waiter(begin))
    monkeypatch.setattr(stack, "_observer_readiness_check", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        stack,
        "_stop_child",
        lambda child, **_kwargs: events.append(("stop", child.spec.name)) or True,
    )

    def fail_port_release(_host: str, port: int, **_kwargs: Any) -> None:
        events.append(("release", port))
        raise stack.StackError("retired process did not release its endpoint")

    monkeypatch.setattr(managed, "_wait_for_port_release", fail_port_release)

    def launch(
        runtime: managed._ProfileRuntime,
        *,
        generation: int,
        **_kwargs: Any,
    ) -> managed._TargetBundle:
        events.append(("launch", runtime.profile.id, generation))
        return _bundle(runtime, generation=generation, fingerprint_character="c")

    monkeypatch.setattr(managed, "_launch_bundle", launch)
    monkeypatch.setattr(
        managed,
        "_activate_bundle",
        lambda candidate, **_kwargs: candidate,
    )

    restored = managed._run_transition(
        begin,
        active,
        runtimes={first_profile.id: first, second_profile.id: second},
        state=state,
        config=_config(tmp_path),
        prepared=stack.PreparedStack(
            stack.StackPaths.from_state_dir(tmp_path),
            _credentials(),
            -1,
        ),
        observer=stack.RunningChild(
            stack.ChildSpec("observer", ("python",)),
            _StaticProcess(),
        ),
        operator=stack.RunningChild(
            stack.ChildSpec("operator", ("python",)),
            _StaticProcess(),
        ),
        children=[],
        deps=stack.RuntimeDeps(output=io.StringIO()),
        redactor=stack._Redactor(),
        stop_requested=lambda: False,
        pump=object(),
    )

    assert restored.runtime.profile.id == first_profile.id
    assert events == [
        ("stop", "target"),
        ("release", _config(tmp_path).target_port),
        ("launch", first_profile.id, 2),
    ]
    assert state.failures == []
    assert (
        "rolling_back",
        {
            "target_available": False,
            "error_code": "target_transition_failed",
        },
    ) in state.phases


def test_observer_preflight_failure_preserves_active_target_before_retirement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_profile = _profile("rules-a", environment="sandbox")
    second_profile = _profile("rules-b", environment="gym")
    first = managed._ProfileRuntime(first_profile, None, None)
    second = managed._ProfileRuntime(second_profile, None, None)
    active = _bundle(first, generation=1, fingerprint_character="a")
    begin = LifecycleCommand(
        method="transition.begin",
        operation_id="operation_1234567890abcdef",
        generation=1,
        params={"profile_id": second_profile.id},
    )
    retirement_ready = LifecycleCommand(
        method="transition.retirement_ready",
        operation_id=begin.operation_id,
        generation=1,
    )
    state = _RecordingState()
    waits: list[set[str]] = []
    readiness_checks: list[str] = []
    stopped: list[str] = []

    def wait_command(*_args: Any, methods: set[str], **_kwargs: Any) -> LifecycleCommand:
        waits.append(methods)
        return retirement_ready

    def fail_readiness(*_args: Any, **_kwargs: Any) -> None:
        readiness_checks.append("authenticated")
        raise stack.StackError("Observer readiness failed")

    monkeypatch.setattr(managed, "_wait_command", wait_command)
    monkeypatch.setattr(stack, "_observer_readiness_check", fail_readiness)
    monkeypatch.setattr(
        managed,
        "_stop_bundle",
        lambda bundle, **_kwargs: stopped.append(bundle.runtime.profile.id),
    )

    result = managed._run_transition(
        begin,
        active,
        runtimes={first_profile.id: first, second_profile.id: second},
        state=state,
        config=_config(tmp_path),
        prepared=stack.PreparedStack(
            stack.StackPaths.from_state_dir(tmp_path),
            _credentials(),
            -1,
        ),
        observer=stack.RunningChild(
            stack.ChildSpec("observer", ("python",)),
            _StaticProcess(),
        ),
        operator=stack.RunningChild(
            stack.ChildSpec("operator", ("python",)),
            _StaticProcess(),
        ),
        children=[],
        deps=stack.RuntimeDeps(output=io.StringIO()),
        redactor=stack._Redactor(),
        stop_requested=lambda: False,
        pump=object(),
    )

    assert result is active
    assert readiness_checks == ["authenticated"]
    assert waits == [{"transition.retirement_ready", "transition.abort"}]
    assert stopped == []
    assert state.phases == [("flushing_pre_retirement", {})]
    assert state.failures == [
        {
            "status": TransitionStatus.FAILED,
            "error_code": "observer_unavailable",
            "active_profile_id": first_profile.id,
            "active_manifest": active.manifest,
            "generation": active.generation,
            "target_available": True,
        }
    ]


def test_observer_loss_during_operator_preflush_is_classified_before_retirement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_profile = _profile("rules-a", environment="sandbox")
    second_profile = _profile("rules-b", environment="gym")
    first = managed._ProfileRuntime(first_profile, None, None)
    second = managed._ProfileRuntime(second_profile, None, None)
    active = _bundle(first, generation=1, fingerprint_character="a")
    begin = LifecycleCommand(
        method="transition.begin",
        operation_id="operation_1234567890abcdef",
        generation=1,
        params={"profile_id": second_profile.id},
    )
    aborted = LifecycleCommand(
        method="transition.abort",
        operation_id=begin.operation_id,
        generation=begin.generation,
        params={"reason_code": "target_client_failed"},
    )
    state = _RecordingState()
    readiness_checks: list[str] = []
    stopped: list[str] = []

    monkeypatch.setattr(managed, "_wait_command", lambda *_args, **_kwargs: aborted)
    monkeypatch.setattr(
        stack,
        "_observer_readiness_check",
        lambda *_args, **_kwargs: readiness_checks.append("authenticated"),
    )
    monkeypatch.setattr(
        managed,
        "_stop_bundle",
        lambda bundle, **_kwargs: stopped.append(bundle.runtime.profile.id),
    )

    result = managed._run_transition(
        begin,
        active,
        runtimes={first_profile.id: first, second_profile.id: second},
        state=state,
        config=_config(tmp_path),
        prepared=stack.PreparedStack(
            stack.StackPaths.from_state_dir(tmp_path),
            _credentials(),
            -1,
        ),
        observer=stack.RunningChild(
            stack.ChildSpec("observer", ("python",)),
            _StaticProcess(1),
        ),
        operator=stack.RunningChild(
            stack.ChildSpec("operator", ("python",)),
            _StaticProcess(),
        ),
        children=[],
        deps=stack.RuntimeDeps(output=io.StringIO()),
        redactor=stack._Redactor(),
        stop_requested=lambda: False,
        pump=object(),
    )

    assert result is active
    assert readiness_checks == []
    assert stopped == []
    assert state.phases == [("flushing_pre_retirement", {})]
    assert state.failures == [
        {
            "status": TransitionStatus.FAILED,
            "error_code": "observer_unavailable",
            "active_profile_id": first_profile.id,
            "active_manifest": active.manifest,
            "generation": active.generation,
            "target_available": True,
        }
    ]


def test_observer_transition_check_polls_around_authenticated_readiness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class _ObservedProcess:
        stdout = None

        def poll(self) -> None:
            events.append("poll")

    monkeypatch.setattr(
        stack,
        "_observer_readiness_check",
        lambda *_args, **_kwargs: events.append("authenticated"),
    )

    managed._require_observer_available(
        stack.RunningChild(
            stack.ChildSpec("observer", ("python",)),
            _ObservedProcess(),
        ),
        config=_config(tmp_path),
        prepared=stack.PreparedStack(
            stack.StackPaths.from_state_dir(tmp_path),
            _credentials(),
            -1,
        ),
        deps=stack.RuntimeDeps(output=io.StringIO()),
    )

    assert events == ["poll", "authenticated", "poll"]


def test_second_observer_check_failure_preserves_target_after_conversation_retirement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_profile = _profile("rules-a", environment="sandbox")
    second_profile = _profile("rules-b", environment="gym")
    first = managed._ProfileRuntime(first_profile, None, None)
    second = managed._ProfileRuntime(second_profile, None, None)
    active = _bundle(first, generation=1, fingerprint_character="a")
    begin = LifecycleCommand(
        method="transition.begin",
        operation_id="operation_1234567890abcdef",
        generation=1,
        params={"profile_id": second_profile.id},
    )
    state = _RecordingState()
    waits: list[set[str]] = []
    readiness_checks: list[str] = []
    stopped: list[str] = []

    def wait_command(*_args: Any, methods: set[str], **_kwargs: Any) -> LifecycleCommand:
        waits.append(methods)
        method = (
            "transition.retirement_ready"
            if "transition.retirement_ready" in methods
            else "transition.retired"
        )
        return LifecycleCommand(
            method=method,
            operation_id=begin.operation_id,
            generation=begin.generation,
        )

    def check_readiness(*_args: Any, **_kwargs: Any) -> None:
        readiness_checks.append("authenticated")
        if len(readiness_checks) == 2:
            raise stack.StackError("Observer failed after retirement approval")

    monkeypatch.setattr(managed, "_wait_command", wait_command)
    monkeypatch.setattr(stack, "_observer_readiness_check", check_readiness)
    monkeypatch.setattr(
        managed,
        "_stop_bundle",
        lambda bundle, **_kwargs: stopped.append(bundle.runtime.profile.id),
    )

    result = managed._run_transition(
        begin,
        active,
        runtimes={first_profile.id: first, second_profile.id: second},
        state=state,
        config=_config(tmp_path),
        prepared=stack.PreparedStack(
            stack.StackPaths.from_state_dir(tmp_path),
            _credentials(),
            -1,
        ),
        observer=stack.RunningChild(
            stack.ChildSpec("observer", ("python",)),
            _StaticProcess(),
        ),
        operator=stack.RunningChild(
            stack.ChildSpec("operator", ("python",)),
            _StaticProcess(),
        ),
        children=[],
        deps=stack.RuntimeDeps(output=io.StringIO()),
        redactor=stack._Redactor(),
        stop_requested=lambda: False,
        pump=object(),
    )

    assert result is active
    assert waits == [
        {"transition.retirement_ready", "transition.abort"},
        {"transition.retired", "transition.abort"},
    ]
    assert readiness_checks == ["authenticated", "authenticated"]
    assert stopped == []
    assert state.phases == [
        ("flushing_pre_retirement", {}),
        ("awaiting_conversation_retirement", {}),
        ("flushing_post_retirement", {}),
    ]
    assert state.failures == [
        {
            "status": TransitionStatus.FAILED,
            "error_code": "observer_unavailable",
            "active_profile_id": first_profile.id,
            "active_manifest": active.manifest,
            "generation": active.generation,
            "target_available": True,
        }
    ]


def test_incomplete_candidate_cleanup_marks_unavailable_without_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_profile = _profile("rules-a", environment="sandbox")
    second_profile = _profile("rules-b", environment="gym")
    first = managed._ProfileRuntime(first_profile, None, None)
    second = managed._ProfileRuntime(second_profile, None, None)
    active = _bundle(first, generation=1, fingerprint_character="a")
    begin = LifecycleCommand(
        method="transition.begin",
        operation_id="operation_1234567890abcdef",
        generation=1,
        params={"profile_id": second_profile.id},
    )
    state = _RecordingState()
    events: list[tuple[Any, ...]] = []

    monkeypatch.setattr(managed, "_wait_command", _retirement_waiter(begin))
    monkeypatch.setattr(stack, "_observer_readiness_check", lambda *_args, **_kwargs: None)

    def stop_bundle(
        bundle: managed._TargetBundle,
        *,
        progress: managed._BundleStopProgress | None = None,
        **_kwargs: Any,
    ) -> None:
        events.append(("stop", bundle.runtime.profile.id))
        if bundle is active:
            assert progress is not None
            progress.target_stopped = True
            return
        raise stack.StackError("candidate worker could not be stopped")

    monkeypatch.setattr(managed, "_stop_bundle", stop_bundle)

    def launch(
        runtime: managed._ProfileRuntime,
        *,
        generation: int,
        **_kwargs: Any,
    ) -> managed._TargetBundle:
        events.append(("launch", runtime.profile.id, generation))
        return _bundle(runtime, generation=generation, fingerprint_character="b")

    monkeypatch.setattr(managed, "_launch_bundle", launch)
    monkeypatch.setattr(
        managed,
        "_activate_bundle",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            stack.StackError("Target activation failed")
        ),
    )

    with pytest.raises(stack.StackError, match="candidate Target cleanup failed"):
        managed._run_transition(
            begin,
            active,
            runtimes={first_profile.id: first, second_profile.id: second},
            state=state,
            config=_config(tmp_path),
            prepared=stack.PreparedStack(
                stack.StackPaths.from_state_dir(tmp_path),
                _credentials(),
                -1,
            ),
            observer=stack.RunningChild(
                stack.ChildSpec("observer", ("python",)),
                _StaticProcess(),
            ),
            operator=stack.RunningChild(
                stack.ChildSpec("operator", ("python",)),
                _StaticProcess(),
            ),
            children=[],
            deps=stack.RuntimeDeps(output=io.StringIO()),
            redactor=stack._Redactor(),
            stop_requested=lambda: False,
            pump=object(),
        )

    assert events == [
        ("stop", first_profile.id),
        ("launch", second_profile.id, 2),
        ("stop", second_profile.id),
    ]
    assert state.failures == [
        {
            "status": TransitionStatus.FAILED_UNAVAILABLE,
            "error_code": "target_transition_failed",
            "rollback_code": "rollback_failed",
            "active_profile_id": None,
            "active_manifest": None,
            "target_available": False,
        }
    ]


def test_incomplete_partial_launch_cleanup_prevents_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_profile = _profile("rules-a", environment="sandbox")
    second_profile = _profile("rules-b", environment="gym")
    first = managed._ProfileRuntime(first_profile, None, None)
    second = managed._ProfileRuntime(second_profile, None, None)
    active = _bundle(first, generation=1, fingerprint_character="a")
    begin = LifecycleCommand(
        method="transition.begin",
        operation_id="operation_1234567890abcdef",
        generation=1,
        params={"profile_id": second_profile.id},
    )
    state = _RecordingState()
    launched: list[str] = []

    monkeypatch.setattr(managed, "_wait_command", _retirement_waiter(begin))
    monkeypatch.setattr(stack, "_observer_readiness_check", lambda *_args, **_kwargs: None)

    def stop_active(
        _bundle: managed._TargetBundle,
        *,
        progress: managed._BundleStopProgress,
        **_kwargs: Any,
    ) -> None:
        progress.target_stopped = True

    monkeypatch.setattr(managed, "_stop_bundle", stop_active)

    def launch(
        runtime: managed._ProfileRuntime,
        **_kwargs: Any,
    ) -> managed._TargetBundle:
        launched.append(runtime.profile.id)
        raise managed._BundleCleanupError(stack.StackError("Target manifest is unavailable"))

    monkeypatch.setattr(managed, "_launch_bundle", launch)

    with pytest.raises(stack.StackError, match="candidate Target cleanup failed"):
        managed._run_transition(
            begin,
            active,
            runtimes={first_profile.id: first, second_profile.id: second},
            state=state,
            config=_config(tmp_path),
            prepared=stack.PreparedStack(
                stack.StackPaths.from_state_dir(tmp_path),
                _credentials(),
                -1,
            ),
            observer=stack.RunningChild(
                stack.ChildSpec("observer", ("python",)),
                _StaticProcess(),
            ),
            operator=stack.RunningChild(
                stack.ChildSpec("operator", ("python",)),
                _StaticProcess(),
            ),
            children=[],
            deps=stack.RuntimeDeps(output=io.StringIO()),
            redactor=stack._Redactor(),
            stop_requested=lambda: False,
            pump=object(),
        )

    assert launched == [second_profile.id]
    assert state.failures == [
        {
            "status": TransitionStatus.FAILED_UNAVAILABLE,
            "error_code": "target_manifest_mismatch",
            "rollback_code": "rollback_failed",
            "active_profile_id": None,
            "active_manifest": None,
            "target_available": False,
        }
    ]
