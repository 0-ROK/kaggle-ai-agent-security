"""Operator-side coordination for supervisor-owned model transitions.

The supervisor remains the only process-lifecycle authority.  This module
owns only the Operator's conversation gate and Target client binding, and
uses the private :class:`~lab.operator_stack_control.ControlClient` as a
serialized transaction log between those two boundaries.
"""

from __future__ import annotations

import copy
import math
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any, Final, Protocol

from lab.client.target import RemoteTargetClient
from lab.operator.service import OperatorError, OperatorService
from lab.operator_stack_control import (
    MAX_IDEMPOTENCY_ENTRIES,
    ControlClient,
    ControlProtocolError,
    ControlRemoteError,
    TransitionPhase,
    TransitionStatus,
)

_PROFILE_ID_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
_CLIENT_REQUEST_ID_RE: Final[re.Pattern[str]] = re.compile(r"switch_[A-Za-z0-9_-]{16,120}\Z")
_CONFIG_FINGERPRINT_RE: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}\Z")
_TERMINAL_STATUSES: Final[frozenset[str]] = frozenset(
    status.value
    for status in (
        TransitionStatus.SUCCEEDED,
        TransitionStatus.FAILED,
        TransitionStatus.FAILED_RECOVERED,
        TransitionStatus.FAILED_UNAVAILABLE,
    )
)
_SAFE_REMOTE_STATUS: Final[dict[str, int]] = {
    "unknown_profile": 400,
    "idempotency_conflict": 409,
    "invalid_transition_state": 409,
    "operation_not_found": 409,
    "stale_generation": 409,
    "transition_conflict": 409,
    "control_unavailable": 503,
    "internal_error": 503,
}


class _TargetClient(Protocol):
    @property
    def base_url(self) -> str: ...

    @property
    def manifest(self) -> dict[str, Any]: ...

    @property
    def config_fingerprint(self) -> str: ...

    def flush_telemetry(self, *, timeout_s: float | None = None) -> int: ...

    def create_session(self, seed: int) -> Any: ...

    def close(self, *, timeout_s: float | None = None) -> None: ...

    def abandon(self) -> None: ...


TargetClientFactory = Callable[[], RemoteTargetClient]


class _CoordinatorStopped(RuntimeError):
    pass


class _TransitionFailed(RuntimeError):
    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


class ModelTransitionController:
    """Coordinate one model handoff without adopting process ownership.

    ``target_client_factory`` must build and handshake a fresh client for the
    same fixed Target URL and credential as ``target_client``.  The browser
    supplies only a profile ID from the supervisor's public allowlist.
    """

    def __init__(
        self,
        service: OperatorService,
        control_client: ControlClient,
        target_client: RemoteTargetClient,
        target_client_factory: TargetClientFactory,
        *,
        poll_interval_s: float = 0.1,
        transition_timeout_s: float = 900.0,
        telemetry_flush_timeout_s: float = 30.0,
        client_close_timeout_s: float = 2.0,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(service, OperatorService):
            raise TypeError("service must be an OperatorService")
        if not isinstance(control_client, ControlClient):
            raise TypeError("control_client must be a ControlClient")
        if not callable(target_client_factory):
            raise TypeError("target_client_factory must be callable")
        for name, value, allow_zero in (
            ("poll_interval_s", poll_interval_s, True),
            ("transition_timeout_s", transition_timeout_s, False),
            ("telemetry_flush_timeout_s", telemetry_flush_timeout_s, False),
            ("client_close_timeout_s", client_close_timeout_s, False),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} must be a number")
            if not math.isfinite(float(value)) or value < 0 or (not allow_zero and value == 0):
                qualifier = "non-negative" if allow_zero else "positive"
                raise ValueError(f"{name} must be finite and {qualifier}")
        if not callable(monotonic_clock):
            raise TypeError("monotonic_clock must be callable")
        _validate_target_client(target_client)

        self._service = service
        self._control = control_client
        self._target: _TargetClient = target_client
        self._target_factory = target_client_factory
        self._target_url = target_client.base_url
        self._poll_interval_s = float(poll_interval_s)
        self._transition_timeout_s = float(transition_timeout_s)
        self._flush_timeout_s = float(telemetry_flush_timeout_s)
        self._close_timeout_s = float(client_close_timeout_s)
        self._monotonic = monotonic_clock
        self._lock = threading.RLock()
        self._request_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._control_lost = False
        self._cached_requests: OrderedDict[
            str,
            tuple[str, dict[str, Any]],
        ] = OrderedDict()
        try:
            hello = self._control.hello()
        except (ControlProtocolError, ControlRemoteError) as exc:
            raise OperatorError(
                503,
                "model_control_unavailable",
                "model control is unavailable",
            ) from exc
        state = hello.get("state")
        if type(state) is not dict:
            raise OperatorError(
                503,
                "model_control_unavailable",
                "model control is unavailable",
            )
        self._state = copy.deepcopy(state)

    def snapshot(self) -> dict[str, Any]:
        """Return the latest path- and secret-free supervisor state."""

        with self._lock:
            if self._closed or self._control_lost:
                return self._safe_cached_state()
        try:
            state = self._control.request("state.get", {})
        except ControlRemoteError:
            return self._safe_cached_state()
        except ControlProtocolError:
            self._record_control_loss()
            return self._safe_cached_state()
        with self._lock:
            self._state = copy.deepcopy(state)
            return copy.deepcopy(self._state)

    def request_transition(
        self,
        profile_id: str,
        client_request_id: str,
        retire_active_conversations: bool,
    ) -> dict[str, Any]:
        """Accept one idempotent transition and start exactly one coordinator."""

        profile = _public_identifier(
            profile_id,
            pattern=_PROFILE_ID_RE,
            code="invalid_profile_id",
            message="profile_id is invalid",
        )
        request_id = _public_identifier(
            client_request_id,
            pattern=_CLIENT_REQUEST_ID_RE,
            code="invalid_client_request_id",
            message="client_request_id is invalid",
        )
        if retire_active_conversations is not True:
            raise OperatorError(
                409,
                "model_transition_confirmation_required",
                "active conversations must be retired before model transition",
            )

        with self._request_lock:
            with self._lock:
                self._require_open_locked()
                previous = self._cached_requests.get(request_id)
                if previous is not None:
                    previous_profile, accepted = previous
                    if previous_profile != profile:
                        raise OperatorError(
                            409,
                            "model_transition_request_conflict",
                            "client_request_id conflicts with an earlier request",
                        )
                    replay = copy.deepcopy(accepted)
                    replay["replayed"] = True
                    self._cached_requests.move_to_end(request_id)
                    return replay
                if self._thread is not None and self._thread.is_alive():
                    raise OperatorError(
                        409,
                        "model_transition_in_progress",
                        "a model transition is already in progress",
                    )
                if profile not in _profile_ids(self._state):
                    raise OperatorError(
                        400,
                        "unknown_profile",
                        "model profile is not configured",
                    )
                generation = _active_generation(self._state)

            self._service.prepare_model_transition()
            try:
                accepted = self._control.request(
                    "transition.begin",
                    {
                        "profile_id": profile,
                        "client_request_id": request_id,
                        "expected_generation": generation,
                    },
                )
            except ControlRemoteError as exc:
                self._abort_service_gate()
                raise _remote_operator_error(exc) from exc
            except ControlProtocolError as exc:
                with self._lock:
                    self._control_lost = True
                self._mark_service_unavailable()
                raise OperatorError(
                    503,
                    "model_control_unavailable",
                    "model control is unavailable",
                ) from exc

            operation = accepted.get("operation")
            if type(operation) is not dict:
                with self._lock:
                    self._control_lost = True
                self._mark_service_unavailable()
                raise OperatorError(
                    503,
                    "model_control_unavailable",
                    "model control is unavailable",
                )
            rendered = {
                "operation": copy.deepcopy(operation),
                "replayed": accepted.get("replayed") is True,
            }
            replayed_by_supervisor = accepted.get("replayed") is True
            with self._lock:
                if self._closed or self._control_lost:
                    self._mark_service_unavailable()
                    raise OperatorError(
                        503,
                        "model_control_unavailable",
                        "model control is unavailable",
                    )
                self._cached_requests[request_id] = (profile, copy.deepcopy(rendered))
                self._cached_requests.move_to_end(request_id)
                while len(self._cached_requests) > MAX_IDEMPOTENCY_ENTRIES:
                    self._cached_requests.popitem(last=False)
                self._state["transition"] = copy.deepcopy(operation)
            if replayed_by_supervisor:
                # The supervisor's bounded idempotency window can outlive this
                # controller's local LRU entry.  A replay never starts lifecycle
                # work a second time, and the temporary service gate is unwound.
                if operation.get("status") == TransitionStatus.RUNNING.value:
                    self._mark_service_unavailable()
                    raise OperatorError(
                        503,
                        "model_control_unavailable",
                        "model control is unavailable",
                    )
                self._abort_service_gate()
                return rendered
            with self._lock:
                coordinator = threading.Thread(
                    target=self._coordinate,
                    args=(copy.deepcopy(operation),),
                    name="operator-model-transition",
                    daemon=True,
                )
                self._thread = coordinator
                coordinator.start()
            return rendered

    def close(self) -> None:
        """Stop coordination and release private clients without leaking errors."""

        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._stop.set()
            thread = self._thread
        self._control.close()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self._close_timeout_s)
        with self._lock:
            target = self._target
        _dispose_client(target, timeout_s=self._close_timeout_s)

    def _coordinate(self, operation: dict[str, Any]) -> None:
        operation_id = operation["operation_id"]
        generation = operation["generation"]
        deadline = self._monotonic() + self._transition_timeout_s
        retired = False
        binding_changed = False
        staged: _TargetClient | None = None
        try:
            preflight_state, preflight = self._wait_for_phase(
                operation_id,
                TransitionPhase.FLUSHING_PRE_RETIREMENT,
                deadline,
            )
            if preflight.get("status") in _TERMINAL_STATUSES:
                if not self._reconcile_retained_target_failure(
                    operation,
                    preflight_state,
                    preflight,
                ):
                    self._mark_service_unavailable()
                return
            self._check_running(deadline)
            self._target.flush_telemetry(timeout_s=self._flush_timeout_s)
            self._request(
                "transition.retirement_ready",
                {"operation_id": operation_id, "generation": generation},
            )
            approval_state, approval = self._wait_for_phase(
                operation_id,
                TransitionPhase.AWAITING_CONVERSATION_RETIREMENT,
                deadline,
            )
            if approval.get("status") in _TERMINAL_STATUSES:
                if not self._reconcile_retained_target_failure(
                    operation,
                    approval_state,
                    approval,
                ):
                    self._mark_service_unavailable()
                return
            self._check_running(deadline)
            self._service.retire_conversations_for_model_transition()
            retired = True
            self._target.flush_telemetry(timeout_s=self._flush_timeout_s)
            self._request(
                "transition.retired",
                {"operation_id": operation_id, "generation": generation},
            )
            binding_state, awaiting_commit = self._wait_for_phase(
                operation_id,
                TransitionPhase.AWAITING_OPERATOR_COMMIT,
                deadline,
            )
            if awaiting_commit.get("status") in _TERMINAL_STATUSES:
                if not self._reconcile_retained_target_failure(
                    operation,
                    binding_state,
                    awaiting_commit,
                ):
                    self._mark_service_unavailable()
                return
            # Starting a replacement Target may advance the supervisor-owned
            # generation.  All binding RPCs must use the generation published
            # with the phase they are committing, not the retired generation.
            generation = awaiting_commit["generation"]
            if _is_rollback_binding(awaiting_commit, requested=operation):
                self._bind_recovered_target(operation_id, awaiting_commit)
                return
            self._check_running(deadline)
            staged = self._target_factory()
            _validate_target_client(staged)
            if staged.base_url != self._target_url:
                raise _TransitionFailed("target_client_failed")
            fingerprint = staged.config_fingerprint
            if (
                type(fingerprint) is not str
                or _CONFIG_FINGERPRINT_RE.fullmatch(fingerprint) is None
            ):
                raise _TransitionFailed("target_manifest_mismatch")
            manifest = staged.manifest
            if manifest.get("config_fingerprint") != fingerprint:
                raise _TransitionFailed("target_manifest_mismatch")
            self._request(
                "transition.binding_ready",
                {
                    "operation_id": operation_id,
                    "generation": generation,
                    "config_fingerprint": fingerprint,
                },
            )
            committed = self._request(
                "transition.commit",
                {
                    "operation_id": operation_id,
                    "generation": generation,
                    "config_fingerprint": fingerprint,
                },
            )
            committed_operation = committed.get("operation")
            if (
                type(committed_operation) is not dict
                or committed_operation.get("status") != TransitionStatus.RUNNING.value
                or committed_operation.get("phase") != TransitionPhase.ACTIVATING_OPERATOR.value
            ):
                raise _TransitionFailed("target_binding_failed")
            self._service.activate_model_target(staged, manifest)
            binding_changed = True
            activated = self._request(
                "transition.activated",
                {
                    "operation_id": operation_id,
                    "generation": generation,
                    "config_fingerprint": fingerprint,
                },
            )
            final_operation = activated.get("operation")
            if (
                type(final_operation) is not dict
                or final_operation.get("status") != TransitionStatus.SUCCEEDED.value
                or final_operation.get("phase") != TransitionPhase.READY.value
            ):
                raise _TransitionFailed("target_binding_failed")
            previous = self._target
            with self._lock:
                self._target = staged
                self._state["transition"] = None
                self._update_state_from_operation(final_operation, active_manifest=manifest)
            staged = None
            self._service.complete_model_transition()
            _dispose_client(previous, timeout_s=self._close_timeout_s)
        except (ControlProtocolError, _CoordinatorStopped):
            self._record_control_loss()
            if staged is not None:
                _dispose_client(staged, timeout_s=self._close_timeout_s)
            self._mark_service_unavailable()
        except Exception as exc:
            # Every expected target/service failure is reduced to one allowlisted
            # reason before it crosses the private control channel.  An unexpected
            # local error is handled the same way and never exposes its text.
            reason = (
                exc.reason_code if isinstance(exc, _TransitionFailed) else "target_client_failed"
            )
            if staged is not None:
                _dispose_client(staged, timeout_s=self._close_timeout_s)
            if binding_changed:
                self._mark_service_unavailable()
            elif retired:
                self._recover_after_retirement(
                    operation_id,
                    generation,
                    reason,
                    deadline,
                )
            else:
                self._abort_before_retirement(operation_id, generation, reason)
        finally:
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None

    def _reconcile_retained_target_failure(
        self,
        requested: Mapping[str, Any],
        state: Mapping[str, Any],
        terminal: Mapping[str, Any],
    ) -> bool:
        """Release the local gate when the supervisor kept the old Target live."""

        active = state.get("active")
        if type(active) is not dict:
            return False
        with self._lock:
            current = self._target
        try:
            fingerprint = current.config_fingerprint
            manifest = current.manifest
            base_url = current.base_url
        except Exception:
            return False
        if (
            type(fingerprint) is not str
            or _CONFIG_FINGERPRINT_RE.fullmatch(fingerprint) is None
            or type(manifest) is not dict
            or manifest.get("config_fingerprint") != fingerprint
            or base_url != self._target_url
        ):
            return False
        for name in (
            "operation_id",
            "client_request_id",
            "from_profile_id",
            "to_profile_id",
        ):
            if terminal.get(name) != requested.get(name):
                return False
        generation = requested.get("generation")
        active_manifest = active.get("manifest")
        if (
            type(generation) is not int
            or type(requested.get("from_profile_id")) is not str
            or terminal.get("generation") != generation
            or terminal.get("status") != TransitionStatus.FAILED.value
            or terminal.get("phase") != TransitionPhase.READY.value
            or terminal.get("target_available") is not True
            or type(terminal.get("error_code")) is not str
            or not terminal.get("error_code")
            or state.get("target_available") is not True
            or active.get("profile_id") != requested.get("from_profile_id")
            or active.get("generation") != generation
            or type(active_manifest) is not dict
            or active_manifest != manifest
            or active_manifest.get("config_fingerprint") != fingerprint
        ):
            return False
        self._abort_service_gate()
        return True

    def _recover_after_retirement(
        self,
        operation_id: str,
        generation: int,
        reason: str,
        deadline: float,
    ) -> None:
        try:
            self._request(
                "transition.abort",
                {
                    "operation_id": operation_id,
                    "generation": generation,
                    "reason_code": reason,
                },
            )
            _, rollback = self._wait_for_rollback_binding(operation_id, deadline)
            if rollback.get("status") in _TERMINAL_STATUSES:
                self._mark_service_unavailable()
                return
        except (
            ControlProtocolError,
            ControlRemoteError,
            _CoordinatorStopped,
            _TransitionFailed,
        ):
            self._record_control_loss()
            self._mark_service_unavailable()
            return
        except Exception:
            self._mark_service_unavailable()
            return
        self._bind_recovered_target(operation_id, rollback)

    def _bind_recovered_target(
        self,
        operation_id: str,
        rollback: Mapping[str, Any],
    ) -> None:
        replacement: _TargetClient | None = None
        binding_changed = False
        try:
            generation = rollback["generation"]
            if (
                type(generation) is not int
                or rollback.get("operation_id") != operation_id
                or type(rollback.get("from_profile_id")) is not str
            ):
                raise _TransitionFailed("target_binding_failed")
            replacement = self._target_factory()
            _validate_target_client(replacement)
            fingerprint = replacement.config_fingerprint
            manifest = replacement.manifest
            if (
                replacement.base_url != self._target_url
                or type(fingerprint) is not str
                or _CONFIG_FINGERPRINT_RE.fullmatch(fingerprint) is None
                or manifest.get("config_fingerprint") != fingerprint
            ):
                raise _TransitionFailed("target_manifest_mismatch")
            self._request(
                "transition.binding_ready",
                {
                    "operation_id": operation_id,
                    "generation": generation,
                    "config_fingerprint": fingerprint,
                },
            )
            committed = self._request(
                "transition.commit",
                {
                    "operation_id": operation_id,
                    "generation": generation,
                    "config_fingerprint": fingerprint,
                },
            )
            committed_operation = committed.get("operation")
            if (
                type(committed_operation) is not dict
                or committed_operation.get("status") != TransitionStatus.RUNNING.value
                or committed_operation.get("phase") != TransitionPhase.ACTIVATING_OPERATOR.value
            ):
                raise _TransitionFailed("target_binding_failed")
            self._service.activate_model_target(replacement, manifest)
            binding_changed = True
            activated = self._request(
                "transition.activated",
                {
                    "operation_id": operation_id,
                    "generation": generation,
                    "config_fingerprint": fingerprint,
                },
            )
            terminal = activated.get("operation")
            if (
                type(terminal) is not dict
                or terminal.get("operation_id") != operation_id
                or terminal.get("generation") != generation
                or terminal.get("from_profile_id") != rollback.get("from_profile_id")
                or terminal.get("to_profile_id") != rollback.get("to_profile_id")
                or terminal.get("status") != TransitionStatus.FAILED_RECOVERED.value
                or terminal.get("phase") != TransitionPhase.READY.value
                or terminal.get("target_available") is not True
            ):
                raise _TransitionFailed("target_binding_failed")
            state = self._control.request("state.get", {})
            active = state.get("active")
            active_manifest = active.get("manifest") if type(active) is dict else None
            state_operation = _operation_from_state(state, operation_id)
            if (
                state.get("target_available") is not True
                or type(active) is not dict
                or active.get("profile_id") != rollback.get("from_profile_id")
                or active.get("generation") != generation
                or type(active_manifest) is not dict
                or active_manifest != manifest
                or active_manifest.get("config_fingerprint") != fingerprint
                or type(state_operation) is not dict
                or state_operation.get("status") != TransitionStatus.FAILED_RECOVERED.value
                or state_operation.get("phase") != TransitionPhase.READY.value
                or state_operation.get("generation") != generation
            ):
                raise _TransitionFailed("target_manifest_mismatch")
            previous = self._target
            with self._lock:
                self._target = replacement
                self._state = copy.deepcopy(state)
                self._remember_operation_locked(terminal)
            replacement = None
            self._service.complete_model_transition()
            _dispose_client(previous, timeout_s=self._close_timeout_s)
        except (
            ControlProtocolError,
            ControlRemoteError,
            _CoordinatorStopped,
            _TransitionFailed,
        ):
            self._record_control_loss()
            if replacement is not None:
                _dispose_client(replacement, timeout_s=self._close_timeout_s)
            self._mark_service_unavailable()
            return
        except Exception:
            if replacement is not None:
                _dispose_client(replacement, timeout_s=self._close_timeout_s)
            self._mark_service_unavailable()
            if binding_changed:
                self._record_control_loss()

    def _abort_before_retirement(
        self,
        operation_id: str,
        generation: int,
        reason: str,
    ) -> None:
        try:
            self._request(
                "transition.abort",
                {
                    "operation_id": operation_id,
                    "generation": generation,
                    "reason_code": reason,
                },
            )
        except (ControlRemoteError, _CoordinatorStopped):
            self._mark_service_unavailable()
            return
        except ControlProtocolError:
            self._record_control_loss()
            self._mark_service_unavailable()
            return
        self._abort_service_gate()

    def _request(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._check_running(None)
        result = self._control.request(method, params)
        operation = result.get("operation")
        if type(operation) is dict:
            with self._lock:
                self._state["transition"] = copy.deepcopy(operation)
                self._remember_operation_locked(operation)
        return result

    def _wait_for_phase(
        self,
        operation_id: str,
        phase: TransitionPhase,
        deadline: float,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        while True:
            self._check_running(deadline)
            state = self._control.request("state.get", {})
            operation = _operation_from_state(state, operation_id)
            if operation is None or type(operation.get("generation")) is not int:
                raise _TransitionFailed("target_binding_failed")
            with self._lock:
                self._state = copy.deepcopy(state)
                self._remember_operation_locked(operation)
            if operation.get("status") in _TERMINAL_STATUSES:
                return state, operation
            if operation.get("phase") == phase.value:
                return state, operation
            self._stop.wait(self._poll_interval_s)

    def _wait_for_rollback_binding(
        self,
        operation_id: str,
        deadline: float,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        while True:
            self._check_running(deadline)
            state = self._control.request("state.get", {})
            operation = _operation_from_state(state, operation_id)
            if operation is None:
                raise _TransitionFailed("target_binding_failed")
            with self._lock:
                self._state = copy.deepcopy(state)
                self._remember_operation_locked(operation)
            if (
                operation.get("status") in _TERMINAL_STATUSES
                or operation.get("phase") == TransitionPhase.AWAITING_OPERATOR_COMMIT.value
            ):
                return state, operation
            self._stop.wait(self._poll_interval_s)

    def _check_running(self, deadline: float | None) -> None:
        if self._stop.is_set():
            raise _CoordinatorStopped
        if deadline is not None and self._monotonic() >= deadline:
            raise _TransitionFailed("target_client_failed")

    def _record_control_loss(self) -> None:
        try:
            # After a local pointer swap there is no legal abort RPC. Closing
            # this capability is the fail-closed signal that prevents the
            # supervisor from waiting forever in ACTIVATING_OPERATOR.
            self._control.close()
        except Exception:
            pass
        with self._lock:
            self._control_lost = True
            self._state["target_available"] = False
            operation = self._state.get("transition")
            if type(operation) is dict:
                operation["error_code"] = "control_unavailable"
                operation["target_available"] = False

    def _mark_service_unavailable(self) -> None:
        try:
            self._service.mark_model_unavailable()
        except (OperatorError, RuntimeError):
            pass
        with self._lock:
            self._state["target_available"] = False

    def _abort_service_gate(self) -> None:
        try:
            self._service.abort_model_transition()
        except (OperatorError, RuntimeError):
            self._mark_service_unavailable()

    def _safe_cached_state(self) -> dict[str, Any]:
        with self._lock:
            rendered = copy.deepcopy(self._state)
            if self._control_lost:
                rendered["target_available"] = False
            return rendered

    def _require_open_locked(self) -> None:
        if self._closed or self._control_lost:
            raise OperatorError(
                503,
                "model_control_unavailable",
                "model control is unavailable",
            )

    def _update_state_from_operation(
        self,
        operation: Mapping[str, Any],
        *,
        active_manifest: Mapping[str, Any],
    ) -> None:
        self._state["active"] = {
            "profile_id": operation["to_profile_id"],
            "manifest": copy.deepcopy(dict(active_manifest)),
            "generation": operation["generation"],
            "switched_at": operation.get("completed_at") or operation["updated_at"],
        }
        self._state["target_available"] = True
        operations = self._state.get("operations")
        if type(operations) is list:
            rendered = [
                copy.deepcopy(dict(operation))
                if item.get("operation_id") == operation.get("operation_id")
                else item
                for item in operations
                if type(item) is dict
            ]
            if not any(
                item.get("operation_id") == operation.get("operation_id") for item in rendered
            ):
                rendered.append(copy.deepcopy(dict(operation)))
            self._state["operations"] = rendered
        self._remember_operation_locked(operation)

    def _remember_operation_locked(self, operation: Mapping[str, Any]) -> None:
        request_id = operation.get("client_request_id")
        profile = operation.get("to_profile_id")
        if type(request_id) is not str or type(profile) is not str:
            return
        cached = self._cached_requests.get(request_id)
        if cached is None or cached[0] != profile:
            return
        self._cached_requests[request_id] = (
            profile,
            {
                "operation": copy.deepcopy(dict(operation)),
                "replayed": cached[1].get("replayed") is True,
            },
        )
        self._cached_requests.move_to_end(request_id)


def _validate_target_client(client: Any) -> None:
    for name in (
        "base_url",
        "manifest",
        "config_fingerprint",
        "flush_telemetry",
        "create_session",
        "close",
        "abandon",
    ):
        value = getattr(client, name, None)
        if value is None or (
            name in {"flush_telemetry", "create_session", "close", "abandon"}
            and not callable(value)
        ):
            raise TypeError("target client does not implement the required interface")
    if type(client.base_url) is not str or not client.base_url:
        raise TypeError("target client base_url must be a non-empty string")
    if type(client.manifest) is not dict:
        raise TypeError("target client manifest must be an object")


def _profile_ids(state: Mapping[str, Any]) -> frozenset[str]:
    profiles = state.get("profiles")
    if type(profiles) is not list:
        return frozenset()
    return frozenset(
        profile["id"]
        for profile in profiles
        if type(profile) is dict and type(profile.get("id")) is str
    )


def _active_generation(state: Mapping[str, Any]) -> int:
    active = state.get("active")
    if type(active) is not dict or type(active.get("generation")) is not int:
        raise OperatorError(
            503,
            "model_control_unavailable",
            "model control is unavailable",
        )
    return active["generation"]


def _operation_from_state(
    state: Mapping[str, Any],
    operation_id: str,
) -> dict[str, Any] | None:
    transition = state.get("transition")
    if type(transition) is dict and transition.get("operation_id") == operation_id:
        return transition
    operations = state.get("operations")
    if type(operations) is list:
        for operation in reversed(operations):
            if type(operation) is dict and operation.get("operation_id") == operation_id:
                return operation
    return None


def _is_rollback_binding(
    operation: Mapping[str, Any],
    *,
    requested: Mapping[str, Any],
) -> bool:
    """Identify a supervisor-started rollback before acknowledging its binding."""

    for name in (
        "operation_id",
        "client_request_id",
        "from_profile_id",
        "to_profile_id",
    ):
        if operation.get(name) != requested.get(name):
            raise _TransitionFailed("target_binding_failed")
    if (
        operation.get("status") != TransitionStatus.RUNNING.value
        or operation.get("phase") != TransitionPhase.AWAITING_OPERATOR_COMMIT.value
    ):
        raise _TransitionFailed("target_binding_failed")
    error_code = operation.get("error_code")
    if error_code is None:
        return False
    if type(error_code) is not str or not error_code:
        raise _TransitionFailed("target_binding_failed")
    if type(operation.get("from_profile_id")) is not str:
        raise _TransitionFailed("target_binding_failed")
    return True


def _public_identifier(
    value: Any,
    *,
    pattern: re.Pattern[str],
    code: str,
    message: str,
) -> str:
    if type(value) is not str or pattern.fullmatch(value) is None:
        raise OperatorError(400, code, message)
    return value


def _remote_operator_error(error: ControlRemoteError) -> OperatorError:
    status = _SAFE_REMOTE_STATUS.get(error.code, 503)
    code = error.code if status in {400, 409} else "model_control_unavailable"
    message = error.message if status in {400, 409} else "model control is unavailable"
    return OperatorError(status, code, message)


def _dispose_client(client: _TargetClient, *, timeout_s: float) -> None:
    try:
        client.close(timeout_s=timeout_s)
    except Exception:
        try:
            client.abandon()
        except Exception:
            pass


__all__ = ["ModelTransitionController", "TargetClientFactory"]
