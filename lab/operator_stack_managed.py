"""Managed model lifecycle for :mod:`lab.operator_stack`.

The public launcher remains the composition root.  This module owns only the
single-writer transition state machine used when an owner-private profile
registry explicitly enables browser model switching.
"""

from __future__ import annotations

import copy
import json
import socket
import threading
import urllib.parse
from dataclasses import dataclass
from typing import Any, Final

import lab.operator_stack as stack
from lab.operator_stack_control import (
    ControlProtocolError,
    ControlServerSession,
    LifecycleCommand,
    ModelControlState,
    TransitionPhase,
    TransitionStatus,
    create_control_socketpair,
)
from lab.operator_stack_profiles import ModelProfile, ModelProfileRegistry
from lab.shared.protocol import canonical_json_bytes, token_matches

_CONTROL_POLL_S: Final[float] = 0.1
_CONTROL_WAIT_S: Final[float] = 900.0
_FINGERPRINT_PREFIX: Final[str] = "sha256:"


@dataclass(slots=True)
class _ProfileRuntime:
    profile: ModelProfile
    worker_spec: stack.ChildSpec | None
    worker_token: str | None
    sensitive_values: tuple[str, ...] = ()


@dataclass(slots=True)
class _TargetBundle:
    runtime: _ProfileRuntime
    target: stack.RunningChild
    worker: stack.RunningChild | None
    manifest: dict[str, Any]
    generation: int


@dataclass(slots=True)
class _BundleStopProgress:
    target_stopped: bool = False
    worker_stopped: bool = False


class _BundleCleanupError(stack.StackError):
    def __init__(self, transition_error: BaseException) -> None:
        super().__init__("candidate bundle cleanup did not complete")
        self.transition_error = transition_error


class _ControlPump:
    """Serve framed requests on a dedicated thread while lifecycle work blocks."""

    def __init__(self, transport: socket.socket, state: ModelControlState) -> None:
        self._session = ControlServerSession(transport, state)
        self._stopping = threading.Event()
        self._failed = threading.Event()
        self._error: BaseException | None = None
        self._thread = threading.Thread(
            target=self._run,
            name="operator-stack-model-control",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        try:
            while not self._stopping.is_set():
                self._session.serve_one()
        except BaseException as exc:
            if not self._stopping.is_set():
                self._error = exc
                self._failed.set()

    def raise_if_failed(self) -> None:
        if not self._failed.is_set():
            return
        error = self._error
        if isinstance(error, ControlProtocolError):
            raise stack.StackError(f"model control failed: {error.message}") from error
        raise stack.StackError("model control failed unexpectedly") from error

    def close(self) -> None:
        self._stopping.set()
        self._session.close()
        self._thread.join(timeout=1.0)


def _profile_runtimes(
    registry: ModelProfileRegistry,
    credentials: stack.StackCredentials,
) -> dict[str, _ProfileRuntime]:
    runtimes: dict[str, _ProfileRuntime] = {}
    worker_tokens: list[str] = []
    for profile in registry.profiles:
        spec = stack._worker_spec(profile)
        token = None
        if spec is not None:
            token = dict(spec.environment).get("VLLM_API_KEY")
            if type(token) is not str or not token:
                raise stack.StackError("managed worker credential is unavailable")
            protected_values = (*credentials.values(), *spec.sensitive_values)
            if any(
                value and value in argument for value in protected_values for argument in spec.argv
            ):
                raise stack.StackError("managed worker argv contains credential material")
            if any(token_matches(token, value) for value in credentials.values()):
                raise stack.StackError(
                    "managed worker and stack credentials must be pairwise distinct"
                )
            if any(token_matches(token, value) for value in worker_tokens):
                raise stack.StackError("managed worker credentials must be pairwise distinct")
            worker_tokens.append(token)
        runtimes[profile.id] = _ProfileRuntime(
            profile,
            spec,
            token,
            () if spec is None else spec.sensitive_values,
        )
    return runtimes


def _worker_readiness_check(
    runtime: _ProfileRuntime,
    *,
    opener: Any,
    timeout_s: float,
) -> None:
    profile = runtime.profile
    if profile.worker_endpoint is None or runtime.worker_token is None:
        raise stack.StackError("managed worker readiness configuration is missing")
    headers, body = stack._http_get(
        opener,
        f"{profile.worker_endpoint}/v1/models",
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {runtime.worker_token}",
        },
        timeout_s=timeout_s,
    )
    content_type = headers.get("Content-Type", "")
    if content_type.partition(";")[0].strip().casefold() != "application/json":
        raise stack.StackError("managed worker readiness Content-Type is invalid")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise stack.StackError("managed worker readiness response is invalid") from exc
    data = payload.get("data") if type(payload) is dict else None
    if (
        type(data) is not list
        or profile.served_model_name is None
        or not any(
            type(item) is dict and item.get("id") == profile.served_model_name for item in data
        )
    ):
        raise stack.StackError("managed worker did not advertise the configured model")


def _target_manifest(
    config: stack.StackConfig,
    credentials: stack.StackCredentials,
    *,
    opener: Any,
    timeout_s: float,
) -> dict[str, Any]:
    handshake = stack._authenticated_json_get(
        opener,
        f"{config.target_url}/v1/handshake",
        credentials.target,
        timeout_s=timeout_s,
    )
    stack._validate_protocol_document(handshake.get("protocol"), label="Target handshake")
    manifest = handshake.get("target")
    if type(manifest) is not dict:
        raise stack.StackError("Target handshake manifest is invalid")
    canonical_json_bytes(manifest)
    return copy.deepcopy(manifest)


def _validate_profile_manifest(profile: ModelProfile, manifest: dict[str, Any]) -> str:
    if (
        manifest.get("schema_version") != 3
        or manifest.get("agent_alias") != profile.agent
        or manifest.get("env_selection") != profile.environment
        or manifest.get("provider") != profile.provider
    ):
        raise stack.StackError("Target manifest does not match the selected profile")
    fingerprint = manifest.get("config_fingerprint")
    if (
        type(fingerprint) is not str
        or not fingerprint.startswith(_FINGERPRINT_PREFIX)
        or len(fingerprint) != len(_FINGERPRINT_PREFIX) + 64
        or any(character not in "0123456789abcdef" for character in fingerprint[7:])
    ):
        raise stack.StackError("Target manifest fingerprint is invalid")
    return fingerprint


def _worker_port(runtime: _ProfileRuntime) -> int | None:
    endpoint = runtime.profile.worker_endpoint
    if endpoint is None:
        return None
    try:
        return urllib.parse.urlsplit(endpoint).port
    except ValueError as exc:  # registry validation should make this unreachable
        raise stack.StackError("managed worker endpoint is invalid") from exc


def _wait_for_port_release(
    host: str,
    port: int,
    *,
    config: stack.StackConfig,
    deps: stack.RuntimeDeps,
) -> None:
    deadline = deps.clock() + config.startup_timeout_s
    while True:
        try:
            if deps.port_checker(host, port):
                return
        except OSError as exc:
            raise stack.StackError("retired process port cannot be checked") from exc
        if deps.clock() >= deadline:
            raise stack.StackError("retired process did not release its endpoint")
        deps.sleep(min(deps.poll_interval_s, max(0.0, deadline - deps.clock())))


def _launch_bundle(
    runtime: _ProfileRuntime,
    *,
    generation: int,
    config: stack.StackConfig,
    prepared: stack.PreparedStack,
    observer: stack.RunningChild,
    children: list[stack.RunningChild],
    deps: stack.RuntimeDeps,
    redactor: stack._Redactor,
    stop_requested: Any,
    state: ModelControlState | None = None,
    operation_id: str | None = None,
) -> _TargetBundle:
    worker: stack.RunningChild | None = None
    target: stack.RunningChild | None = None
    worker_port: int | None = None
    try:
        if runtime.worker_spec is not None:
            worker_port = _worker_port(runtime)
            if worker_port is None or not deps.port_checker("127.0.0.1", worker_port):
                raise stack.StackError("managed worker endpoint is already in use")
            if state is not None and operation_id is not None:
                state.set_phase(
                    operation_id,
                    TransitionPhase.STARTING_WORKER,
                    generation=generation,
                    target_available=False,
                )
            worker = stack._launch_child(
                runtime.worker_spec,
                prepared,
                registry=children,
                deps=deps,
                redactor=redactor,
            )
            if state is not None and operation_id is not None:
                state.set_phase(operation_id, TransitionPhase.WAITING_WORKER)
            stack._wait_until_ready(
                "Worker",
                lambda timeout: _worker_readiness_check(
                    runtime,
                    opener=deps.opener,
                    timeout_s=timeout,
                ),
                (observer, worker),
                timeout_s=config.startup_timeout_s,
                stop_requested=stop_requested,
                deps=deps,
                redactor=redactor,
            )

        if state is not None and operation_id is not None:
            state.set_phase(
                operation_id,
                TransitionPhase.STARTING_TARGET,
                generation=generation,
                target_available=False,
            )
        target = stack._launch_child(
            stack._target_spec(config, prepared.paths, runtime.profile),
            prepared,
            registry=children,
            deps=deps,
            redactor=redactor,
        )
        if state is not None and operation_id is not None:
            state.set_phase(operation_id, TransitionPhase.WAITING_TARGET)
        required = (observer, target) if worker is None else (observer, worker, target)
        stack._wait_until_ready(
            "Target",
            lambda timeout: stack._target_readiness_check(
                config,
                prepared.credentials,
                opener=deps.opener,
                timeout_s=timeout,
                clock=deps.clock,
            ),
            required,
            timeout_s=config.startup_timeout_s,
            stop_requested=stop_requested,
            deps=deps,
            redactor=redactor,
        )
        if state is not None and operation_id is not None:
            state.set_phase(operation_id, TransitionPhase.VERIFYING_TARGET)
        manifest = _target_manifest(
            config,
            prepared.credentials,
            opener=deps.opener,
            timeout_s=min(2.0, config.startup_timeout_s),
        )
        if state is not None and operation_id is not None:
            state.set_phase(operation_id, TransitionPhase.VERIFYING_MANIFEST)
        _validate_profile_manifest(runtime.profile, manifest)
        return _TargetBundle(runtime, target, worker, manifest, generation)
    except BaseException as exc:
        cleanup_complete = not isinstance(exc, stack._ChildCleanupError)
        cleanup_targets: tuple[tuple[stack.RunningChild | None, int | None], ...] = (
            (target, config.target_port),
            (worker, worker_port),
        )
        for child, port in cleanup_targets:
            if child is None:
                continue
            try:
                if not stack._stop_child(child, deps=deps, redactor=redactor):
                    cleanup_complete = False
            except Exception:
                cleanup_complete = False
            if port is not None:
                try:
                    _wait_for_port_release(
                        "127.0.0.1",
                        port,
                        config=config,
                        deps=deps,
                    )
                except Exception:
                    cleanup_complete = False
        if not cleanup_complete:
            raise _BundleCleanupError(exc) from exc
        raise


def _stop_bundle(
    bundle: _TargetBundle,
    *,
    config: stack.StackConfig,
    deps: stack.RuntimeDeps,
    redactor: stack._Redactor,
    state: ModelControlState | None = None,
    operation_id: str | None = None,
    progress: _BundleStopProgress | None = None,
) -> None:
    progress = _BundleStopProgress() if progress is None else progress
    if state is not None and operation_id is not None:
        state.set_phase(operation_id, TransitionPhase.STOPPING_TARGET)
    if not stack._stop_child(bundle.target, deps=deps, redactor=redactor):
        raise stack.StackError("Target process could not be stopped")
    progress.target_stopped = True
    _wait_for_port_release(
        "127.0.0.1",
        config.target_port,
        config=config,
        deps=deps,
    )
    if bundle.worker is not None:
        if state is not None and operation_id is not None:
            state.set_phase(operation_id, TransitionPhase.STOPPING_WORKER)
        if not stack._stop_child(bundle.worker, deps=deps, redactor=redactor):
            raise stack.StackError("model worker process could not be stopped")
        progress.worker_stopped = True
        port = _worker_port(bundle.runtime)
        if port is not None:
            _wait_for_port_release(
                "127.0.0.1",
                port,
                config=config,
                deps=deps,
            )


def _check_required_children(
    observer: stack.RunningChild,
    operator: stack.RunningChild,
    *,
    active: _TargetBundle | None,
    candidate: _TargetBundle | None,
) -> None:
    if operator.process.poll() is not None:
        raise stack.StackError("Operator exited during a model transition")
    for bundle in (active, candidate):
        if bundle is None:
            continue
        if bundle.target.process.poll() is not None:
            raise stack.StackError("Target exited during a model transition")
        if bundle.worker is not None and bundle.worker.process.poll() is not None:
            raise stack.StackError("model worker exited during a model transition")
    # Observer loss is allowed during an already-running static conversation,
    # but a managed transition cannot prove the candidate manifest persisted.
    if observer.process.poll() is not None and candidate is not None:
        raise stack.StackError("Observer is unavailable during a model transition")


def _wait_command(
    state: ModelControlState,
    *,
    operation_id: str,
    methods: set[str],
    config: stack.StackConfig,
    deps: stack.RuntimeDeps,
    stop_requested: Any,
    pump: _ControlPump,
    observer: stack.RunningChild,
    operator: stack.RunningChild,
    active: _TargetBundle | None,
    candidate: _TargetBundle | None,
) -> LifecycleCommand:
    deadline = deps.clock() + max(_CONTROL_WAIT_S, config.startup_timeout_s)
    while True:
        if stop_requested():
            raise stack._StopRequested
        pump.raise_if_failed()
        _check_required_children(
            observer,
            operator,
            active=active,
            candidate=candidate,
        )
        remaining = deadline - deps.clock()
        if remaining <= 0:
            raise stack.StackError("model transition control timed out")
        command = state.next_command(timeout_s=min(_CONTROL_POLL_S, remaining))
        if command is None:
            continue
        if command.operation_id != operation_id or command.method not in methods:
            if command.requires_acknowledgement:
                command.reject("invalid_transition_state")
            raise stack.StackError("model transition control sequence is invalid")
        return command


def _activate_bundle(
    candidate: _TargetBundle,
    *,
    operation_id: str,
    terminal: str,
    failure_code: str | None,
    previous_profile_id: str | None,
    state: ModelControlState,
    config: stack.StackConfig,
    deps: stack.RuntimeDeps,
    stop_requested: Any,
    pump: _ControlPump,
    observer: stack.RunningChild,
    operator: stack.RunningChild,
    active: _TargetBundle | None,
) -> _TargetBundle:
    fingerprint = _validate_profile_manifest(candidate.runtime.profile, candidate.manifest)
    state.set_phase(
        operation_id,
        TransitionPhase.AWAITING_OPERATOR_COMMIT,
        generation=candidate.generation,
        target_available=False,
    )
    binding = _wait_command(
        state,
        operation_id=operation_id,
        methods={"transition.binding_ready", "transition.abort"},
        config=config,
        deps=deps,
        stop_requested=stop_requested,
        pump=pump,
        observer=observer,
        operator=operator,
        active=active,
        candidate=candidate,
    )
    if binding.method == "transition.abort":
        raise stack.StackError("Operator rejected the candidate Target")
    if binding.params.get("config_fingerprint") != fingerprint:
        raise stack.StackError("Operator staged a different Target manifest")

    commit = _wait_command(
        state,
        operation_id=operation_id,
        methods={"transition.commit", "transition.abort"},
        config=config,
        deps=deps,
        stop_requested=stop_requested,
        pump=pump,
        observer=observer,
        operator=operator,
        active=active,
        candidate=candidate,
    )
    if commit.method == "transition.abort":
        raise stack.StackError("Operator aborted the candidate Target")
    if commit.params.get("config_fingerprint") != fingerprint:
        commit.reject("invalid_transition_state")
        raise stack.StackError("Operator commit fingerprint does not match the candidate")
    state.set_phase(
        operation_id,
        TransitionPhase.ACTIVATING_OPERATOR,
        generation=candidate.generation,
        target_available=True,
    )
    commit.acknowledge()

    activated = _wait_command(
        state,
        operation_id=operation_id,
        methods={"transition.activated"},
        config=config,
        deps=deps,
        stop_requested=stop_requested,
        pump=pump,
        observer=observer,
        operator=operator,
        active=candidate,
        candidate=None,
    )
    if activated.params.get("config_fingerprint") != fingerprint:
        activated.reject("invalid_transition_state")
        raise stack.StackError("Operator activated a different Target manifest")
    if terminal == "success":
        state.complete_success(
            operation_id,
            profile_id=candidate.runtime.profile.id,
            manifest=candidate.manifest,
            generation=candidate.generation,
        )
    else:
        if previous_profile_id != candidate.runtime.profile.id or failure_code is None:
            activated.reject("invalid_transition_state")
            raise stack.StackError("rollback Target identity is invalid")
        state.complete_failure(
            operation_id,
            status=TransitionStatus.FAILED_RECOVERED,
            error_code=failure_code,
            rollback_code="previous_profile_restarted",
            active_profile_id=candidate.runtime.profile.id,
            active_manifest=candidate.manifest,
            generation=candidate.generation,
            target_available=True,
        )
    activated.acknowledge()
    return candidate


def _complete_available_failure(
    state: ModelControlState,
    operation_id: str,
    active: _TargetBundle,
    *,
    code: str,
) -> None:
    state.complete_failure(
        operation_id,
        status=TransitionStatus.FAILED,
        error_code=code,
        active_profile_id=active.runtime.profile.id,
        active_manifest=active.manifest,
        generation=active.generation,
        target_available=True,
    )


def _complete_unavailable_failure(
    state: ModelControlState,
    operation_id: str,
    *,
    code: str,
) -> None:
    state.complete_failure(
        operation_id,
        status=TransitionStatus.FAILED_UNAVAILABLE,
        error_code=code,
        rollback_code="rollback_failed",
        active_profile_id=None,
        active_manifest=None,
        target_available=False,
    )


def _transition_error_code(exc: BaseException) -> str:
    if isinstance(exc, _BundleCleanupError):
        exc = exc.transition_error
    if isinstance(exc, stack._StopRequested):
        return "stack_stopping"
    if "observer" in str(exc).casefold():
        return "observer_unavailable"
    if "manifest" in str(exc).casefold():
        return "target_manifest_mismatch"
    if "worker" in str(exc).casefold():
        return "worker_start_failed"
    if "control" in str(exc).casefold() or isinstance(exc, ControlProtocolError):
        return "control_failed"
    return "target_transition_failed"


def _require_observer_available(
    observer: stack.RunningChild,
    *,
    config: stack.StackConfig,
    prepared: stack.PreparedStack,
    deps: stack.RuntimeDeps,
) -> None:
    """Prove the Observer stayed alive across an authenticated readiness check."""

    try:
        if observer.process.poll() is not None:
            raise stack.StackError("Observer process is unavailable")
        stack._observer_readiness_check(
            config,
            prepared.credentials,
            opener=deps.opener,
            timeout_s=min(2.0, config.startup_timeout_s),
            clock=deps.clock,
        )
        if observer.process.poll() is not None:
            raise stack.StackError("Observer process is unavailable")
    except Exception as exc:
        raise stack.StackError("Observer is unavailable for model transition") from exc


def _run_transition(
    begin: LifecycleCommand,
    active: _TargetBundle,
    *,
    runtimes: dict[str, _ProfileRuntime],
    state: ModelControlState,
    config: stack.StackConfig,
    prepared: stack.PreparedStack,
    observer: stack.RunningChild,
    operator: stack.RunningChild,
    children: list[stack.RunningChild],
    deps: stack.RuntimeDeps,
    redactor: stack._Redactor,
    stop_requested: Any,
    pump: _ControlPump,
) -> _TargetBundle:
    operation_id = begin.operation_id
    desired_id = begin.params["profile_id"]
    desired = runtimes.get(desired_id)
    if desired is None:
        _complete_available_failure(state, operation_id, active, code="unknown_profile")
        return active

    state.set_phase(operation_id, TransitionPhase.FLUSHING_PRE_RETIREMENT)
    retirement_ready = _wait_command(
        state,
        operation_id=operation_id,
        methods={"transition.retirement_ready", "transition.abort"},
        config=config,
        deps=deps,
        stop_requested=stop_requested,
        pump=pump,
        observer=observer,
        operator=operator,
        active=active,
        candidate=None,
    )
    if retirement_ready.method == "transition.abort":
        try:
            _require_observer_available(
                observer,
                config=config,
                prepared=prepared,
                deps=deps,
            )
        except stack.StackError:
            code = "observer_unavailable"
        else:
            code = "operator_aborted"
        _complete_available_failure(state, operation_id, active, code=code)
        return active
    try:
        _require_observer_available(
            observer,
            config=config,
            prepared=prepared,
            deps=deps,
        )
    except stack.StackError:
        _complete_available_failure(
            state,
            operation_id,
            active,
            code="observer_unavailable",
        )
        return active

    state.set_phase(operation_id, TransitionPhase.AWAITING_CONVERSATION_RETIREMENT)
    retired = _wait_command(
        state,
        operation_id=operation_id,
        methods={"transition.retired", "transition.abort"},
        config=config,
        deps=deps,
        stop_requested=stop_requested,
        pump=pump,
        observer=observer,
        operator=operator,
        active=active,
        candidate=None,
    )
    if retired.method == "transition.abort":
        _complete_available_failure(state, operation_id, active, code="operator_aborted")
        return active

    state.set_phase(operation_id, TransitionPhase.FLUSHING_POST_RETIREMENT)
    retirement = _BundleStopProgress()
    candidate: _TargetBundle | None = None
    generation = active.generation
    try:
        # The Operator has already confirmed strict conversation retirement.
        # This second guard protects the still-running Target from a later
        # Observer failure; only the pre-approval guard can preserve sessions.
        _require_observer_available(
            observer,
            config=config,
            prepared=prepared,
            deps=deps,
        )
        _stop_bundle(
            active,
            config=config,
            deps=deps,
            redactor=redactor,
            state=state,
            operation_id=operation_id,
            progress=retirement,
        )
        generation += 1
        candidate = _launch_bundle(
            desired,
            generation=generation,
            config=config,
            prepared=prepared,
            observer=observer,
            children=children,
            deps=deps,
            redactor=redactor,
            stop_requested=stop_requested,
            state=state,
            operation_id=operation_id,
        )
        return _activate_bundle(
            candidate,
            operation_id=operation_id,
            terminal="success",
            failure_code=None,
            previous_profile_id=active.runtime.profile.id,
            state=state,
            config=config,
            deps=deps,
            stop_requested=stop_requested,
            pump=pump,
            observer=observer,
            operator=operator,
            active=None,
        )
    except stack._StopRequested:
        raise
    except BaseException as exc:
        code = _transition_error_code(exc)
        candidate_cleanup_failed = isinstance(exc, _BundleCleanupError)
        if candidate is not None:
            try:
                _stop_bundle(candidate, config=config, deps=deps, redactor=redactor)
            except Exception:
                candidate_cleanup_failed = True
        if candidate_cleanup_failed:
            _complete_unavailable_failure(state, operation_id, code=code)
            raise stack.StackError("candidate Target cleanup failed") from exc
        if not retirement.target_stopped:
            _complete_available_failure(state, operation_id, active, code=code)
            return active

        state.set_phase(
            operation_id,
            TransitionPhase.ROLLING_BACK,
            target_available=False,
            error_code=code,
        )
        rollback: _TargetBundle | None = None
        try:
            generation += 1
            rollback = _launch_bundle(
                active.runtime,
                generation=generation,
                config=config,
                prepared=prepared,
                observer=observer,
                children=children,
                deps=deps,
                redactor=redactor,
                stop_requested=stop_requested,
                state=state,
                operation_id=operation_id,
            )
            return _activate_bundle(
                rollback,
                operation_id=operation_id,
                terminal="rollback",
                failure_code=code,
                previous_profile_id=active.runtime.profile.id,
                state=state,
                config=config,
                deps=deps,
                stop_requested=stop_requested,
                pump=pump,
                observer=observer,
                operator=operator,
                active=None,
            )
        except stack._StopRequested:
            raise
        except BaseException:
            if rollback is not None:
                try:
                    _stop_bundle(rollback, config=config, deps=deps, redactor=redactor)
                except Exception:
                    pass
            _complete_unavailable_failure(state, operation_id, code=code)
            raise stack.StackError("model transition and rollback failed") from exc


def _monitor_managed(
    active: _TargetBundle,
    *,
    state: ModelControlState,
    observer: stack.RunningChild,
    operator: stack.RunningChild,
    runtimes: dict[str, _ProfileRuntime],
    config: stack.StackConfig,
    prepared: stack.PreparedStack,
    children: list[stack.RunningChild],
    deps: stack.RuntimeDeps,
    redactor: stack._Redactor,
    stop_requested: Any,
    pump: _ControlPump,
) -> int:
    observer_degraded = False
    while True:
        if stop_requested():
            return 0
        pump.raise_if_failed()
        if operator.process.poll() is not None:
            raise stack.StackError("Operator exited unexpectedly")
        if active.target.process.poll() is not None:
            raise stack.StackError("Target exited unexpectedly")
        if active.worker is not None and active.worker.process.poll() is not None:
            raise stack.StackError("model worker exited unexpectedly")
        if observer.process.poll() is not None and not observer_degraded:
            observer_degraded = True
            stack._write_log(
                deps,
                "Observer exited; archive and live telemetry are unavailable",
                redactor=redactor,
            )
        command = state.next_command(timeout_s=deps.poll_interval_s)
        if command is None:
            continue
        if command.method != "transition.begin":
            if command.requires_acknowledgement:
                command.reject("invalid_transition_state")
            raise stack.StackError("unexpected model lifecycle command")
        active = _run_transition(
            command,
            active,
            runtimes=runtimes,
            state=state,
            config=config,
            prepared=prepared,
            observer=observer,
            operator=operator,
            children=children,
            deps=deps,
            redactor=redactor,
            stop_requested=stop_requested,
            pump=pump,
        )


def _shutdown_registry(
    children: list[stack.RunningChild],
    operator: stack.RunningChild | None,
) -> list[stack.RunningChild]:
    """Keep every child record while making reverse cleanup stop Operator first."""

    if operator is None:
        return list(children)
    return [child for child in children if child is not operator] + [operator]


def run_managed_supervisor(
    config: stack.StackConfig,
    *,
    deps: stack.RuntimeDeps | None = None,
    stop_requested: Any = lambda: False,
) -> int:
    """Run the managed profile stack with one supervisor-owned lifecycle writer."""

    deps = stack.RuntimeDeps() if deps is None else deps
    prepared: stack.PreparedStack | None = None
    operator_ipv6_guard: Any = None
    children: list[stack.RunningChild] = []
    redactor = stack._Redactor()
    control_pump: _ControlPump | None = None
    operator_socket: socket.socket | None = None
    operator: stack.RunningChild | None = None
    ready = False
    result = 2
    try:
        registry = stack._load_profile_registry(config)
        if not registry.switching_enabled:
            raise stack.StackError("managed profile registry did not enable switching")
        operator_ipv6_guard = deps.operator_ipv6_guard_factory(config.operator_port)
        prepared = stack._prepare_state(config, deps=deps)
        runtimes = _profile_runtimes(registry, prepared.credentials)
        worker_secrets = tuple(
            secret for runtime in runtimes.values() for secret in runtime.sensitive_values
        )
        redactor = stack._Redactor((*prepared.credentials.values(), *worker_secrets))

        observer = stack._launch_child(
            stack._observer_spec(config, prepared.paths),
            prepared,
            registry=children,
            deps=deps,
            redactor=redactor,
        )
        stack._wait_until_ready(
            "Observer",
            lambda timeout: stack._observer_readiness_check(
                config,
                prepared.credentials,
                opener=deps.opener,
                timeout_s=timeout,
                clock=deps.clock,
            ),
            (observer,),
            timeout_s=config.startup_timeout_s,
            stop_requested=stop_requested,
            deps=deps,
            redactor=redactor,
        )
        active = _launch_bundle(
            runtimes[registry.default_profile],
            generation=1,
            config=config,
            prepared=prepared,
            observer=observer,
            children=children,
            deps=deps,
            redactor=redactor,
            stop_requested=stop_requested,
        )

        state = ModelControlState(
            profiles=registry.public_summaries(),
            active_profile_id=active.runtime.profile.id,
            active_manifest=active.manifest,
            generation=active.generation,
            configured=True,
            lifecycle_ack_timeout_s=min(30.0, config.startup_timeout_s),
        )
        supervisor_socket, operator_socket = create_control_socketpair()
        control_pump = _ControlPump(supervisor_socket, state)
        control_pump.start()
        operator_spec = stack._operator_spec(
            config,
            prepared.paths,
            control_fd=operator_socket.fileno(),
        )
        operator = stack._launch_child(
            operator_spec,
            prepared,
            registry=children,
            deps=deps,
            redactor=redactor,
        )
        operator_socket.close()
        operator_socket = None
        stack._wait_until_ready(
            "Operator",
            lambda timeout: stack._operator_readiness_check(
                config,
                opener=deps.opener,
                timeout_s=timeout,
            ),
            tuple(children),
            timeout_s=config.startup_timeout_s,
            stop_requested=stop_requested,
            deps=deps,
            redactor=redactor,
        )
        ready = True
        stack._display_ready_message(
            config,
            prepared.paths,
            deps=deps,
            redactor=redactor,
        )
        if config.open_browser and not stop_requested():
            stack._open_browser_async(
                config.operator_url,
                deps=deps,
                redactor=redactor,
            )
        result = _monitor_managed(
            active,
            state=state,
            observer=observer,
            operator=operator,
            runtimes=runtimes,
            config=config,
            prepared=prepared,
            children=children,
            deps=deps,
            redactor=redactor,
            stop_requested=stop_requested,
            pump=control_pump,
        )
    except (stack._StopRequested, KeyboardInterrupt):
        result = 0
    except Exception as exc:
        stack._write_log_best_effort(
            deps,
            f"managed stack failed: {exc}",
            redactor=redactor,
        )
        result = 1 if ready else 2
    finally:
        if operator_socket is not None:
            operator_socket.close()
        if control_pump is not None:
            control_pump.close()
        stopped = stack._shutdown_children(
            _shutdown_registry(children, operator),
            deps=deps,
            redactor=redactor,
        )
        if not stopped and result == 0:
            result = 1
        if prepared is not None:
            try:
                prepared.close()
            except OSError:
                if result == 0:
                    result = 1
        if operator_ipv6_guard is not None:
            try:
                operator_ipv6_guard.close()
            except Exception:
                if result == 0:
                    result = 1
    return result


__all__ = ["run_managed_supervisor"]
