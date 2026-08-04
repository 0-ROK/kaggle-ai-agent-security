"""Private framed control channel and model-transition state for the stack.

The channel is an inherited ``AF_UNIX`` socketpair capability.  It never
accepts process arguments or filesystem paths: the Operator may select only a
profile ID that the supervisor validated at startup.  Lifecycle work is
delivered through a thread-safe queue so a single executor can own every
process mutation while the control reader remains responsive.
"""

from __future__ import annotations

import copy
import datetime as dt
import math
import queue
import re
import secrets
import socket
import struct
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Final

from lab.shared.protocol import LabError, canonical_json_bytes, decode_json_object

CONTROL_PROTOCOL_VERSION: Final[int] = 1
CONTROL_FRAME_LIMIT: Final[int] = 64 * 1024
DEFAULT_CONTROL_IO_TIMEOUT_S: Final[float] = 30.0
CONTROL_PUBLIC_COMPONENT_LIMIT: Final[int] = 16 * 1024
CONTROL_PUBLIC_STATE_LIMIT: Final[int] = CONTROL_FRAME_LIMIT - 2048
MAX_CONTROL_REQUEST_ID: Final[int] = 2**63 - 1
MAX_IDEMPOTENCY_ENTRIES: Final[int] = 256
IDEMPOTENCY_TTL_S: Final[float] = 8 * 60 * 60
MAX_PUBLIC_PROFILES: Final[int] = 64
MAX_PUBLIC_OPERATION_HISTORY: Final[int] = 32
MAX_STAGE_HISTORY: Final[int] = 64

_HEADER = struct.Struct(">I")
_NO_TRANSPORT_TIMEOUT = object()
_PROFILE_ID_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
_CLIENT_REQUEST_ID_RE: Final[re.Pattern[str]] = re.compile(r"switch_[A-Za-z0-9_-]{16,120}\Z")
_OPERATION_ID_RE: Final[re.Pattern[str]] = re.compile(r"operation_[A-Za-z0-9_-]{16,120}\Z")
_CONFIG_FINGERPRINT_RE: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}\Z")
_SAFE_CODE_RE: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_PUBLIC_AGENTS: Final[frozenset[str]] = frozenset({"deterministic", "gpt_oss_vllm", "gemma_4_vllm"})
_PUBLIC_ENVIRONMENTS: Final[frozenset[str]] = frozenset({"sandbox", "gym"})
_PUBLIC_QUALIFICATIONS: Final[frozenset[str]] = frozenset(
    {"built_in", "fidelity", "qualified", "unqualified"}
)

CONTROL_METHODS: Final[frozenset[str]] = frozenset(
    {
        "hello",
        "state.get",
        "transition.begin",
        "transition.retirement_ready",
        "transition.retired",
        "transition.binding_ready",
        "transition.commit",
        "transition.activated",
        "transition.abort",
    }
)
ABORT_REASON_CODES: Final[frozenset[str]] = frozenset(
    {
        "operator_shutdown",
        "target_client_failed",
        "target_handshake_failed",
        "target_manifest_mismatch",
        "target_binding_failed",
    }
)

_REMOTE_ERRORS: Final[dict[str, str]] = {
    "control_unavailable": "model control is unavailable",
    "idempotency_conflict": "model transition request ID conflicts with an earlier request",
    "internal_error": "model control failed",
    "invalid_transition_state": "model transition is not valid in the current state",
    "operation_not_found": "model transition operation was not found",
    "stale_generation": "model transition generation is stale",
    "transition_conflict": "another model transition is already in progress",
    "unknown_profile": "model profile is not configured",
}
_PROTOCOL_ERRORS: Final[dict[str, str]] = {
    "control_eof": "model control channel closed",
    "control_frame_too_large": "model control frame exceeds the size limit",
    "control_invalid_frame": "model control frame is invalid",
    "control_invalid_message": "model control message is invalid",
    "control_not_canonical": "model control frame is not canonical",
    "control_timeout": "model control channel timed out",
    "control_transport_error": "model control transport failed",
    "control_truncated_frame": "model control frame is truncated",
}


class TransitionPhase(str, Enum):
    READY = "ready"
    QUIESCING = "quiescing"
    FLUSHING_PRE_RETIREMENT = "flushing_pre_retirement"
    AWAITING_CONVERSATION_RETIREMENT = "awaiting_conversation_retirement"
    FLUSHING_POST_RETIREMENT = "flushing_post_retirement"
    STOPPING_TARGET = "stopping_target"
    STOPPING_WORKER = "stopping_worker"
    STARTING_WORKER = "starting_worker"
    WAITING_WORKER = "waiting_worker"
    STARTING_TARGET = "starting_target"
    WAITING_TARGET = "waiting_target"
    VERIFYING_TARGET = "verifying_target"
    VERIFYING_MANIFEST = "verifying_manifest"
    AWAITING_OPERATOR_COMMIT = "awaiting_operator_commit"
    ACTIVATING_OPERATOR = "activating_operator"
    ROLLING_BACK = "rolling_back"
    ABORTING = "aborting"
    UNAVAILABLE = "unavailable"


class TransitionStatus(str, Enum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    FAILED_RECOVERED = "failed_recovered"
    FAILED_UNAVAILABLE = "failed_unavailable"


class ControlProtocolError(RuntimeError):
    """A fatal framing or schema violation on the private capability."""

    def __init__(self, code: str) -> None:
        message = _PROTOCOL_ERRORS.get(code)
        if message is None:
            raise ValueError("unknown control protocol error code")
        super().__init__(message)
        self.code = code
        self.message = message


class ControlStateError(RuntimeError):
    """A safe logical transition rejection that may be returned to the peer."""

    def __init__(self, code: str) -> None:
        message = _REMOTE_ERRORS.get(code)
        if message is None:
            raise ValueError("unknown control state error code")
        super().__init__(message)
        self.code = code
        self.message = message


class ControlRemoteError(RuntimeError):
    """A validated logical error returned by the other control endpoint."""

    def __init__(self, code: str, message: str) -> None:
        if _REMOTE_ERRORS.get(code) != message:
            raise ValueError("remote control error must use a static error")
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class ControlRequest:
    request_id: int
    method: str
    params: dict[str, Any]


@dataclass(frozen=True, slots=True)
class LifecycleCommand:
    """One validated non-blocking command consumed by the lifecycle executor."""

    method: str
    operation_id: str
    generation: int
    params: dict[str, Any] = field(default_factory=dict)
    _completion: _LifecycleCompletion | None = field(
        default=None,
        repr=False,
        compare=False,
    )

    @property
    def requires_acknowledgement(self) -> bool:
        return self._completion is not None

    def acknowledge(self) -> None:
        """Release a correlated commit/activation RPC after lifecycle mutation."""

        if self._completion is None:
            raise RuntimeError("this lifecycle command does not require acknowledgement")
        self._completion.resolve(None)

    def reject(self, code: str) -> None:
        """Release a correlated RPC with one static logical control error."""

        if self._completion is None:
            raise RuntimeError("this lifecycle command does not require acknowledgement")
        self._completion.resolve(ControlStateError(code))


class _LifecycleCompletion:
    __slots__ = ("_ack_validator", "_event", "_lock", "_result", "_resolved")

    def __init__(self, ack_validator: Callable[[], None]) -> None:
        self._ack_validator = ack_validator
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._result: str | None = None
        self._resolved = False

    def resolve(self, error: ControlStateError | None) -> None:
        with self._lock:
            if self._resolved:
                raise RuntimeError("lifecycle command was already acknowledged")
            if error is None:
                self._ack_validator()
            self._result = None if error is None else error.code
            self._resolved = True
            self._event.set()

    def wait(self, timeout_s: float) -> None:
        if not self._event.wait(timeout_s):
            raise ControlProtocolError("control_timeout")
        if self._result is not None:
            raise ControlStateError(self._result)


@dataclass(slots=True)
class _Stage:
    phase: TransitionPhase
    started_at: str
    started_mono: float
    ended_at: str | None = None
    ended_mono: float | None = None


@dataclass(slots=True)
class _Operation:
    operation_id: str
    client_request_id: str
    from_profile_id: str | None
    to_profile_id: str
    generation: int
    status: TransitionStatus
    phase: TransitionPhase
    requested_at: str
    updated_at: str
    requested_mono: float
    updated_mono: float
    completed_at: str | None = None
    completed_mono: float | None = None
    error_code: str | None = None
    rollback_code: str | None = None
    target_available: bool = True
    retirement_ready_requested: bool = False
    retired_requested: bool = False
    binding_fingerprint: str | None = None
    commit_fingerprint: str | None = None
    commit_completion: _LifecycleCompletion | None = None
    activated_fingerprint: str | None = None
    activated_completion: _LifecycleCompletion | None = None
    abort_reason: str | None = None
    stages: list[_Stage] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _IdempotencyRecord:
    fingerprint: bytes
    operation_id: str
    expires_at: float


class ModelControlState:
    """Thread-safe public state plus the lifecycle command handoff queue."""

    def __init__(
        self,
        *,
        profiles: Sequence[Mapping[str, Any]],
        active_profile_id: str | None,
        active_manifest: Mapping[str, Any] | None,
        generation: int = 1,
        switched_at: str | None = None,
        configured: bool = True,
        lifecycle_ack_timeout_s: float = 30.0,
        monotonic_clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], dt.datetime] | None = None,
        operation_id_factory: Callable[[], str] | None = None,
    ) -> None:
        if type(configured) is not bool:
            raise TypeError("configured must be a boolean")
        if type(generation) is not int or generation < 0:
            raise ValueError("generation must be a non-negative integer")
        if not isinstance(lifecycle_ack_timeout_s, (int, float)) or isinstance(
            lifecycle_ack_timeout_s, bool
        ):
            raise TypeError("lifecycle_ack_timeout_s must be a number")
        if not math.isfinite(float(lifecycle_ack_timeout_s)) or lifecycle_ack_timeout_s <= 0:
            raise ValueError("lifecycle_ack_timeout_s must be finite and positive")
        if not callable(monotonic_clock):
            raise TypeError("monotonic_clock must be callable")
        if wall_clock is not None and not callable(wall_clock):
            raise TypeError("wall_clock must be callable")
        if operation_id_factory is not None and not callable(operation_id_factory):
            raise TypeError("operation_id_factory must be callable")
        self._profiles = _public_profiles(profiles)
        self._profile_ids = frozenset(profile["id"] for profile in self._profiles)
        if active_profile_id is not None:
            _profile_id(active_profile_id)
            if active_profile_id not in self._profile_ids:
                raise ValueError("active_profile_id must name a configured profile")
            if not isinstance(active_manifest, Mapping):
                raise TypeError("active_manifest must be a mapping for an active profile")
        elif active_manifest is not None:
            raise ValueError("active_manifest requires an active profile")
        self._active_profile_id = active_profile_id
        self._active_manifest = _json_mapping(active_manifest)
        self._generation = generation
        self._configured = configured
        self._lifecycle_ack_timeout_s = float(lifecycle_ack_timeout_s)
        self._target_available = active_profile_id is not None
        self._monotonic = monotonic_clock
        self._wall = wall_clock or (lambda: dt.datetime.now(tz=dt.UTC))
        self._operation_id_factory = operation_id_factory or (
            lambda: f"operation_{secrets.token_urlsafe(24)}"
        )
        self._switched_at = (
            self._timestamp()
            if switched_at is None
            else _utc_timestamp(switched_at, name="switched_at")
        )
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)
        self._commands: queue.Queue[LifecycleCommand] = queue.Queue()
        self._operations: dict[str, _Operation] = {}
        self._history: deque[str] = deque(maxlen=MAX_PUBLIC_OPERATION_HISTORY)
        self._current_operation_id: str | None = None
        self._idempotency: OrderedDict[str, _IdempotencyRecord] = OrderedDict()
        self._revision = 1

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now_mono = self._monotonic()
            current = self._current_operation()
            result = {
                "configured": self._configured,
                "profiles": copy.deepcopy(self._profiles),
                "active": self._active_snapshot(),
                "transition": (
                    None if current is None else self._operation_snapshot(current, now_mono)
                ),
                "operations": [],
                "target_available": self._target_available,
                "revision": self._revision,
            }
            projected: list[dict[str, Any]] = []
            for identifier in reversed(self._history):
                if identifier == self._current_operation_id:
                    continue
                operation = self._operations.get(identifier)
                if operation is None:
                    continue
                projected.append(self._operation_snapshot(operation, now_mono))
                result["operations"] = list(reversed(projected))
                if len(canonical_json_bytes(result)) > CONTROL_PUBLIC_STATE_LIMIT:
                    projected.pop()
                    result["operations"] = list(reversed(projected))
                    break
            if len(canonical_json_bytes(result)) > CONTROL_PUBLIC_STATE_LIMIT:
                raise RuntimeError("model control public state exceeds the frame limit")
            return result

    def wait_for_revision(self, revision: int, *, timeout_s: float) -> int:
        if type(revision) is not int or revision < 0:
            raise ValueError("revision must be a non-negative integer")
        if not isinstance(timeout_s, (int, float)) or isinstance(timeout_s, bool):
            raise TypeError("timeout_s must be a number")
        if not math.isfinite(float(timeout_s)) or timeout_s < 0:
            raise ValueError("timeout_s must be finite and non-negative")
        with self._changed:
            if self._revision != revision:
                return self._revision
            self._changed.wait(timeout=float(timeout_s))
            return self._revision

    def next_command(self, *, timeout_s: float | None = None) -> LifecycleCommand | None:
        if timeout_s is not None:
            if not isinstance(timeout_s, (int, float)) or isinstance(timeout_s, bool):
                raise TypeError("timeout_s must be a number or None")
            if not math.isfinite(float(timeout_s)) or timeout_s < 0:
                raise ValueError("timeout_s must be finite and non-negative")
        try:
            if timeout_s is None:
                return self._commands.get()
            if timeout_s == 0:
                return self._commands.get_nowait()
            return self._commands.get(timeout=float(timeout_s))
        except queue.Empty:
            return None

    def handle(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        """Apply one already schema-validated RPC without blocking on lifecycle work."""

        if method == "state.get":
            return self.snapshot()
        if method == "transition.begin":
            return self._begin(params)
        if method in {
            "transition.retirement_ready",
            "transition.retired",
            "transition.binding_ready",
            "transition.commit",
            "transition.activated",
            "transition.abort",
        }:
            return self._transition_command(method, params)
        raise ControlProtocolError("control_invalid_message")

    def set_phase(
        self,
        operation_id: str,
        phase: TransitionPhase | str,
        *,
        generation: int | None = None,
        target_available: bool | None = None,
        error_code: str | None = None,
        rollback_code: str | None = None,
    ) -> dict[str, Any]:
        """Advance lifecycle-owned state and publish a new revision."""

        resolved_phase = TransitionPhase(phase)
        with self._lock:
            operation = self._running_operation(operation_id)
            if generation is not None:
                _generation(generation)
                if generation != operation.generation:
                    operation.generation = generation
                    operation.binding_fingerprint = None
                    operation.commit_fingerprint = None
                    operation.commit_completion = None
                    operation.activated_fingerprint = None
                    operation.activated_completion = None
                    operation.abort_reason = None
            if target_available is not None:
                if type(target_available) is not bool:
                    raise TypeError("target_available must be a boolean")
                operation.target_available = target_available
                self._target_available = target_available
            if error_code is not None:
                operation.error_code = _safe_public_code(error_code, name="error_code")
            if rollback_code is not None:
                operation.rollback_code = _safe_public_code(
                    rollback_code,
                    name="rollback_code",
                )
            self._advance_phase(operation, resolved_phase)
            self._bump()
            return self._operation_snapshot(operation, self._monotonic())

    def complete_success(
        self,
        operation_id: str,
        *,
        profile_id: str,
        manifest: Mapping[str, Any],
        generation: int,
        switched_at: str | None = None,
    ) -> dict[str, Any]:
        resolved_profile = _profile_id(profile_id)
        if resolved_profile not in self._profile_ids:
            raise ControlStateError("unknown_profile")
        resolved_generation = _generation(generation)
        resolved_manifest = _json_mapping(manifest)
        if resolved_manifest is None:
            raise TypeError("manifest must be a mapping")
        with self._lock:
            operation = self._running_operation(operation_id)
            if operation.activated_fingerprint is None:
                raise ControlStateError("invalid_transition_state")
            if (
                resolved_profile != operation.to_profile_id
                or resolved_generation != operation.generation
            ):
                raise ControlStateError("invalid_transition_state")
            self._active_profile_id = resolved_profile
            self._active_manifest = resolved_manifest
            self._generation = resolved_generation
            self._switched_at = (
                self._timestamp()
                if switched_at is None
                else _utc_timestamp(switched_at, name="switched_at")
            )
            self._target_available = True
            operation.generation = resolved_generation
            operation.target_available = True
            self._finish_operation(
                operation,
                status=TransitionStatus.SUCCEEDED,
                phase=TransitionPhase.READY,
            )
            return self._operation_snapshot(operation, self._monotonic())

    def complete_failure(
        self,
        operation_id: str,
        *,
        status: TransitionStatus | str,
        error_code: str,
        rollback_code: str | None = None,
        active_profile_id: str | None = None,
        active_manifest: Mapping[str, Any] | None = None,
        generation: int | None = None,
        target_available: bool,
        switched_at: str | None = None,
    ) -> dict[str, Any]:
        resolved_status = TransitionStatus(status)
        if resolved_status not in {
            TransitionStatus.FAILED,
            TransitionStatus.FAILED_RECOVERED,
            TransitionStatus.FAILED_UNAVAILABLE,
        }:
            raise ValueError("failure status must be terminal")
        if type(target_available) is not bool:
            raise TypeError("target_available must be a boolean")
        resolved_error = _safe_public_code(error_code, name="error_code")
        resolved_rollback = (
            None
            if rollback_code is None
            else _safe_public_code(rollback_code, name="rollback_code")
        )
        if active_profile_id is not None:
            _profile_id(active_profile_id)
            if active_profile_id not in self._profile_ids:
                raise ControlStateError("unknown_profile")
        resolved_manifest = _json_mapping(active_manifest)
        if target_available and (active_profile_id is None or resolved_manifest is None):
            raise ValueError("an available target requires an active profile and manifest")
        if not target_available and (
            active_profile_id is not None or resolved_manifest is not None
        ):
            raise ValueError("an unavailable target cannot have an active profile or manifest")
        if generation is not None:
            _generation(generation)
        resolved_switched_at = (
            None if switched_at is None else _utc_timestamp(switched_at, name="switched_at")
        )
        if (resolved_status is TransitionStatus.FAILED_RECOVERED and not target_available) or (
            resolved_status is TransitionStatus.FAILED_UNAVAILABLE and target_available
        ):
            raise ValueError("failure status does not match target availability")
        with self._lock:
            operation = self._running_operation(operation_id)
            if resolved_status is TransitionStatus.FAILED_RECOVERED:
                if (
                    operation.activated_fingerprint is None
                    or active_profile_id != operation.from_profile_id
                ):
                    raise ControlStateError("invalid_transition_state")
            self._active_profile_id = active_profile_id
            self._active_manifest = resolved_manifest
            if generation is not None:
                self._generation = generation
                operation.generation = generation
            self._target_available = target_available
            if target_available and (
                resolved_status is TransitionStatus.FAILED_RECOVERED
                or resolved_switched_at is not None
            ):
                self._switched_at = resolved_switched_at or self._timestamp()
            operation.target_available = target_available
            operation.error_code = resolved_error
            operation.rollback_code = resolved_rollback
            terminal_phase = (
                TransitionPhase.READY if target_available else TransitionPhase.UNAVAILABLE
            )
            self._finish_operation(operation, status=resolved_status, phase=terminal_phase)
            return self._operation_snapshot(operation, self._monotonic())

    def _begin(self, params: Mapping[str, Any]) -> dict[str, Any]:
        profile_id = params["profile_id"]
        client_request_id = params["client_request_id"]
        expected_generation = params["expected_generation"]
        fingerprint = canonical_json_bytes(
            {
                "profile_id": profile_id,
                "client_request_id": client_request_id,
                "expected_generation": expected_generation,
            }
        )
        with self._lock:
            if not self._configured:
                raise ControlStateError("control_unavailable")
            now = self._monotonic()
            self._purge_idempotency(now)
            previous = self._idempotency.get(client_request_id)
            if previous is not None:
                if previous.fingerprint != fingerprint:
                    raise ControlStateError("idempotency_conflict")
                operation = self._operations.get(previous.operation_id)
                if operation is None:
                    raise ControlStateError("control_unavailable")
                self._idempotency.move_to_end(client_request_id)
                return {
                    "operation": self._operation_snapshot(operation, now),
                    "replayed": True,
                }
            if expected_generation != self._generation:
                raise ControlProtocolError("control_invalid_message")
            if profile_id not in self._profile_ids:
                raise ControlStateError("unknown_profile")
            current = self._current_operation()
            if current is not None and current.status is TransitionStatus.RUNNING:
                raise ControlStateError("transition_conflict")
            operation_id = self._new_operation_id()
            timestamp = self._timestamp()
            operation = _Operation(
                operation_id=operation_id,
                client_request_id=client_request_id,
                from_profile_id=self._active_profile_id,
                to_profile_id=profile_id,
                generation=self._generation,
                status=TransitionStatus.RUNNING,
                phase=TransitionPhase.QUIESCING,
                requested_at=timestamp,
                updated_at=timestamp,
                requested_mono=now,
                updated_mono=now,
                target_available=self._target_available,
                stages=[
                    _Stage(
                        phase=TransitionPhase.QUIESCING,
                        started_at=timestamp,
                        started_mono=now,
                    )
                ],
            )
            self._operations[operation_id] = operation
            self._history.append(operation_id)
            self._current_operation_id = operation_id
            self._remember_idempotency(
                client_request_id,
                _IdempotencyRecord(
                    fingerprint=fingerprint,
                    operation_id=operation_id,
                    expires_at=now + IDEMPOTENCY_TTL_S,
                ),
            )
            self._commands.put(
                LifecycleCommand(
                    method="transition.begin",
                    operation_id=operation_id,
                    generation=operation.generation,
                    params={"profile_id": profile_id},
                )
            )
            self._bump()
            return {
                "operation": self._operation_snapshot(operation, now),
                "replayed": False,
            }

    def _transition_command(
        self,
        method: str,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        completion: _LifecycleCompletion | None = None
        replayed = False
        with self._lock:
            operation = self._operations.get(params["operation_id"])
            if operation is None:
                raise ControlStateError("operation_not_found")
            if params["generation"] != operation.generation:
                raise ControlProtocolError("control_invalid_message")
            fingerprint = params.get("config_fingerprint")
            if method == "transition.retirement_ready" and operation.retirement_ready_requested:
                replayed = True
            elif method == "transition.retired" and operation.retired_requested:
                replayed = True
            elif method == "transition.binding_ready" and operation.binding_fingerprint:
                self._require_idempotent_value(
                    expected=operation.binding_fingerprint,
                    received=fingerprint,
                )
                replayed = True
            elif method == "transition.commit" and operation.commit_fingerprint:
                self._require_idempotent_value(
                    expected=operation.commit_fingerprint,
                    received=fingerprint,
                )
                completion = operation.commit_completion
                if completion is None:
                    raise ControlStateError("control_unavailable")
                replayed = True
            elif method == "transition.activated" and operation.activated_fingerprint:
                self._require_idempotent_value(
                    expected=operation.activated_fingerprint,
                    received=fingerprint,
                )
                completion = operation.activated_completion
                if completion is None:
                    raise ControlStateError("control_unavailable")
                replayed = True
            elif method == "transition.abort" and operation.abort_reason:
                self._require_idempotent_value(
                    expected=operation.abort_reason,
                    received=params["reason_code"],
                )
                replayed = True

            if not replayed:
                if operation.status is not TransitionStatus.RUNNING:
                    raise ControlStateError("invalid_transition_state")
                payload: dict[str, Any] = {}
                if method == "transition.retirement_ready":
                    if operation.phase is not TransitionPhase.FLUSHING_PRE_RETIREMENT:
                        raise ControlStateError("invalid_transition_state")
                    operation.retirement_ready_requested = True
                elif method == "transition.retired":
                    if operation.phase is not TransitionPhase.AWAITING_CONVERSATION_RETIREMENT:
                        raise ControlStateError("invalid_transition_state")
                    operation.retired_requested = True
                elif method == "transition.binding_ready":
                    if operation.phase is not TransitionPhase.AWAITING_OPERATOR_COMMIT:
                        raise ControlStateError("invalid_transition_state")
                    operation.binding_fingerprint = fingerprint
                    payload["config_fingerprint"] = fingerprint
                elif method == "transition.commit":
                    if (
                        operation.phase is not TransitionPhase.AWAITING_OPERATOR_COMMIT
                        or operation.binding_fingerprint is None
                        or fingerprint != operation.binding_fingerprint
                    ):
                        raise ControlStateError("invalid_transition_state")
                    operation.commit_fingerprint = fingerprint
                    completion = self._lifecycle_completion(
                        method=method,
                        operation=operation,
                        fingerprint=fingerprint,
                    )
                    operation.commit_completion = completion
                    payload["config_fingerprint"] = fingerprint
                elif method == "transition.activated":
                    if (
                        operation.phase is not TransitionPhase.ACTIVATING_OPERATOR
                        or operation.commit_fingerprint is None
                        or fingerprint != operation.commit_fingerprint
                    ):
                        raise ControlStateError("invalid_transition_state")
                    operation.activated_fingerprint = fingerprint
                    completion = self._lifecycle_completion(
                        method=method,
                        operation=operation,
                        fingerprint=fingerprint,
                    )
                    operation.activated_completion = completion
                    payload["config_fingerprint"] = fingerprint
                elif method == "transition.abort":
                    if operation.activated_fingerprint is not None:
                        raise ControlStateError("invalid_transition_state")
                    operation.abort_reason = params["reason_code"]
                    payload["reason_code"] = operation.abort_reason
                    self._advance_phase(operation, TransitionPhase.ABORTING)
                else:
                    raise AssertionError("unexpected transition method")
                command = LifecycleCommand(
                    method=method,
                    operation_id=operation.operation_id,
                    generation=operation.generation,
                    params=payload,
                    _completion=completion,
                )
                self._commands.put(command)
                self._touch_operation(operation)
                self._bump()
            operation_id = operation.operation_id
        if completion is not None:
            completion.wait(self._lifecycle_ack_timeout_s)
        with self._lock:
            current = self._operations.get(operation_id)
            if current is None:
                raise ControlStateError("operation_not_found")
            return {"operation": self._operation_snapshot(current, self._monotonic())}

    @staticmethod
    def _require_idempotent_value(*, expected: Any, received: Any) -> None:
        if received != expected:
            raise ControlStateError("idempotency_conflict")

    def _lifecycle_completion(
        self,
        *,
        method: str,
        operation: _Operation,
        fingerprint: Any,
    ) -> _LifecycleCompletion:
        operation_id = operation.operation_id
        generation = operation.generation
        return _LifecycleCompletion(
            lambda: self._validate_lifecycle_ack(
                method=method,
                operation_id=operation_id,
                generation=generation,
                fingerprint=fingerprint,
            )
        )

    def _validate_lifecycle_ack(
        self,
        *,
        method: str,
        operation_id: str,
        generation: int,
        fingerprint: Any,
    ) -> None:
        with self._lock:
            operation = self._operations.get(operation_id)
            if operation is None or operation.generation != generation:
                raise ControlStateError("invalid_transition_state")
            if method == "transition.commit":
                valid = (
                    operation.status is TransitionStatus.RUNNING
                    and operation.phase is TransitionPhase.ACTIVATING_OPERATOR
                    and operation.commit_fingerprint == fingerprint
                )
            elif method == "transition.activated":
                valid = (
                    operation.status
                    in {TransitionStatus.SUCCEEDED, TransitionStatus.FAILED_RECOVERED}
                    and operation.phase is TransitionPhase.READY
                    and operation.target_available
                    and operation.activated_fingerprint == fingerprint
                )
            else:
                raise AssertionError("unexpected acknowledged transition method")
            if not valid:
                raise ControlStateError("invalid_transition_state")

    def _running_operation(self, operation_id: str) -> _Operation:
        operation = self._operations.get(operation_id)
        if operation is None:
            raise ControlStateError("operation_not_found")
        if operation.status is not TransitionStatus.RUNNING:
            raise ControlStateError("invalid_transition_state")
        return operation

    def _current_operation(self) -> _Operation | None:
        if self._current_operation_id is None:
            return None
        return self._operations.get(self._current_operation_id)

    def _advance_phase(self, operation: _Operation, phase: TransitionPhase) -> None:
        now_mono = self._monotonic()
        now = self._timestamp()
        if operation.phase is phase:
            return
        if operation.stages:
            current = operation.stages[-1]
            if current.ended_mono is None:
                current.ended_mono = now_mono
                current.ended_at = now
        operation.phase = phase
        operation.stages.append(_Stage(phase=phase, started_at=now, started_mono=now_mono))
        if len(operation.stages) > MAX_STAGE_HISTORY:
            del operation.stages[: len(operation.stages) - MAX_STAGE_HISTORY]
        operation.updated_at = now
        operation.updated_mono = now_mono

    def _touch_operation(self, operation: _Operation) -> None:
        operation.updated_at = self._timestamp()
        operation.updated_mono = self._monotonic()

    def _finish_operation(
        self,
        operation: _Operation,
        *,
        status: TransitionStatus,
        phase: TransitionPhase,
    ) -> None:
        self._advance_phase(operation, phase)
        now_mono = self._monotonic()
        now = self._timestamp()
        if operation.stages and operation.stages[-1].ended_mono is None:
            operation.stages[-1].ended_mono = now_mono
            operation.stages[-1].ended_at = now
        operation.status = status
        operation.completed_at = now
        operation.completed_mono = now_mono
        operation.updated_at = now
        operation.updated_mono = now_mono
        self._current_operation_id = None
        self._bump()

    def _active_snapshot(self) -> dict[str, Any] | None:
        if self._active_profile_id is None or self._active_manifest is None:
            return None
        return {
            "profile_id": self._active_profile_id,
            "manifest": copy.deepcopy(self._active_manifest),
            "generation": self._generation,
            "switched_at": self._switched_at,
        }

    @staticmethod
    def _stage_snapshot(stage: _Stage, now_mono: float) -> dict[str, Any]:
        end_mono = now_mono if stage.ended_mono is None else stage.ended_mono
        return {
            "phase": stage.phase.value,
            "started_at": stage.started_at,
            "ended_at": stage.ended_at,
            "duration_ms": max(0, round((end_mono - stage.started_mono) * 1000)),
        }

    def _operation_snapshot(self, operation: _Operation, now_mono: float) -> dict[str, Any]:
        elapsed_end = now_mono if operation.completed_mono is None else operation.completed_mono
        return {
            "operation_id": operation.operation_id,
            "client_request_id": operation.client_request_id,
            "from_profile_id": operation.from_profile_id,
            "to_profile_id": operation.to_profile_id,
            "generation": operation.generation,
            "status": operation.status.value,
            "phase": operation.phase.value,
            "requested_at": operation.requested_at,
            "updated_at": operation.updated_at,
            "completed_at": operation.completed_at,
            "elapsed_ms": max(0, round((elapsed_end - operation.requested_mono) * 1000)),
            "stage_history": [self._stage_snapshot(stage, now_mono) for stage in operation.stages],
            "error_code": operation.error_code,
            "rollback_code": operation.rollback_code,
            "target_available": operation.target_available,
        }

    def _new_operation_id(self) -> str:
        for _ in range(8):
            operation_id = self._operation_id_factory()
            if (
                type(operation_id) is str
                and _OPERATION_ID_RE.fullmatch(operation_id) is not None
                and operation_id not in self._operations
            ):
                return operation_id
        raise ControlStateError("control_unavailable")

    def _remember_idempotency(
        self,
        client_request_id: str,
        record: _IdempotencyRecord,
    ) -> None:
        self._idempotency[client_request_id] = record
        self._idempotency.move_to_end(client_request_id)
        while len(self._idempotency) > MAX_IDEMPOTENCY_ENTRIES:
            self._idempotency.popitem(last=False)
        self._prune_operations()

    def _purge_idempotency(self, now: float) -> None:
        expired = [key for key, value in self._idempotency.items() if value.expires_at <= now]
        for key in expired:
            del self._idempotency[key]
        self._prune_operations()

    def _prune_operations(self) -> None:
        retained = set(self._history)
        if self._current_operation_id is not None:
            retained.add(self._current_operation_id)
        retained.update(record.operation_id for record in self._idempotency.values())
        for operation_id in tuple(self._operations):
            if operation_id not in retained:
                del self._operations[operation_id]

    def _bump(self) -> None:
        self._revision += 1
        self._changed.notify_all()

    def _timestamp(self) -> str:
        value = self._wall()
        if not isinstance(value, dt.datetime) or value.tzinfo is None:
            raise RuntimeError("wall clock must return a timezone-aware datetime")
        return value.astimezone(dt.UTC).isoformat(timespec="milliseconds")


def create_control_socketpair() -> tuple[socket.socket, socket.socket]:
    """Create the supervisor/Operator capability with no ambient inheritance."""

    supervisor, operator = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        supervisor.set_inheritable(False)
        operator.set_inheritable(False)
    except Exception:
        supervisor.close()
        operator.close()
        raise
    return supervisor, operator


def send_control_frame(
    transport: Any,
    value: Mapping[str, Any],
    *,
    timeout_s: float = DEFAULT_CONTROL_IO_TIMEOUT_S,
) -> None:
    """Send one canonical bounded object with a four-byte network-order prefix."""

    if not isinstance(value, Mapping):
        raise TypeError("control frame must be a mapping")
    try:
        payload = canonical_json_bytes(dict(value))
    except LabError as exc:
        raise ControlProtocolError("control_invalid_frame") from exc
    if not payload or len(payload) > CONTROL_FRAME_LIMIT:
        raise ControlProtocolError("control_frame_too_large")
    frame = _HEADER.pack(len(payload)) + payload
    resolved_timeout = _positive_timeout(timeout_s, name="timeout_s")
    previous_timeout = _replace_transport_timeout(transport, resolved_timeout)
    try:
        transport.sendall(frame)
    except (TimeoutError, socket.timeout) as exc:
        raise ControlProtocolError("control_timeout") from exc
    except OSError as exc:
        raise ControlProtocolError("control_transport_error") from exc
    finally:
        _restore_transport_timeout(transport, previous_timeout)


def receive_control_frame(
    transport: Any,
    *,
    first_byte_timeout_s: float | None = None,
    frame_timeout_s: float = DEFAULT_CONTROL_IO_TIMEOUT_S,
) -> dict[str, Any]:
    """Receive and strictly decode one canonical bounded object."""

    first_timeout = (
        None
        if first_byte_timeout_s is None
        else _positive_timeout(first_byte_timeout_s, name="first_byte_timeout_s")
    )
    frame_timeout = _positive_timeout(frame_timeout_s, name="frame_timeout_s")
    previous_timeout = _replace_transport_timeout(transport, first_timeout)
    try:
        header = _receive_exact(
            transport,
            _HEADER.size,
            first=True,
            first_timeout_s=first_timeout,
            frame_timeout_s=frame_timeout,
        )
        (length,) = _HEADER.unpack(header)
        if length == 0:
            raise ControlProtocolError("control_invalid_frame")
        if length > CONTROL_FRAME_LIMIT:
            raise ControlProtocolError("control_frame_too_large")
        payload = _receive_exact(
            transport,
            length,
            first=False,
            first_timeout_s=frame_timeout,
            frame_timeout_s=frame_timeout,
        )
        try:
            value = decode_json_object(payload, max_bytes=CONTROL_FRAME_LIMIT)
        except LabError as exc:
            raise ControlProtocolError("control_invalid_frame") from exc
        try:
            canonical = canonical_json_bytes(value)
        except LabError as exc:
            raise ControlProtocolError("control_invalid_frame") from exc
        if canonical != payload:
            raise ControlProtocolError("control_not_canonical")
        return value
    finally:
        _restore_transport_timeout(transport, previous_timeout)


def _receive_exact(
    transport: Any,
    size: int,
    *,
    first: bool,
    first_timeout_s: float | None,
    frame_timeout_s: float,
) -> bytes:
    data = bytearray()
    while len(data) < size:
        timeout = first_timeout_s if not data else frame_timeout_s
        _set_transport_timeout(transport, timeout)
        try:
            chunk = transport.recv(size - len(data))
        except (TimeoutError, socket.timeout) as exc:
            raise ControlProtocolError("control_timeout") from exc
        except OSError as exc:
            raise ControlProtocolError("control_transport_error") from exc
        if not chunk:
            code = "control_eof" if first and not data else "control_truncated_frame"
            raise ControlProtocolError(code)
        data.extend(chunk)
    return bytes(data)


def validate_control_request(value: Any) -> ControlRequest:
    obj = _exact_object(
        value,
        fields={"version", "request_id", "method", "params"},
        context="request",
    )
    if obj["version"] != CONTROL_PROTOCOL_VERSION or type(obj["version"]) is not int:
        raise ControlProtocolError("control_invalid_message")
    request_id = _uint(obj["request_id"], name="request_id")
    method = obj["method"]
    if type(method) is not str or method not in CONTROL_METHODS:
        raise ControlProtocolError("control_invalid_message")
    params = obj["params"]
    if type(params) is not dict:
        raise ControlProtocolError("control_invalid_message")
    _validate_params(method, params)
    return ControlRequest(request_id=request_id, method=method, params=copy.deepcopy(params))


def _validate_params(method: str, params: dict[str, Any]) -> None:
    if method == "hello":
        obj = _exact_object(params, fields={"role"}, context="hello params")
        if obj["role"] != "operator":
            raise ControlProtocolError("control_invalid_message")
        return
    if method == "state.get":
        _exact_object(params, fields=set(), context="state params")
        return
    if method == "transition.begin":
        obj = _exact_object(
            params,
            fields={"profile_id", "client_request_id", "expected_generation"},
            context="begin params",
        )
        _profile_id(obj["profile_id"])
        if (
            type(obj["client_request_id"]) is not str
            or _CLIENT_REQUEST_ID_RE.fullmatch(obj["client_request_id"]) is None
        ):
            raise ControlProtocolError("control_invalid_message")
        _generation(obj["expected_generation"])
        return
    common = _exact_object(
        params,
        fields=(
            {"operation_id", "generation", "reason_code"}
            if method == "transition.abort"
            else {"operation_id", "generation"}
            if method in {"transition.retirement_ready", "transition.retired"}
            else {"operation_id", "generation", "config_fingerprint"}
        ),
        context="transition params",
    )
    _operation_id(common["operation_id"])
    _generation(common["generation"])
    if method == "transition.abort":
        if common["reason_code"] not in ABORT_REASON_CODES:
            raise ControlProtocolError("control_invalid_message")
    elif method not in {"transition.retirement_ready", "transition.retired"}:
        if (
            type(common["config_fingerprint"]) is not str
            or _CONFIG_FINGERPRINT_RE.fullmatch(common["config_fingerprint"]) is None
        ):
            raise ControlProtocolError("control_invalid_message")


def success_response(request_id: int, result: Mapping[str, Any]) -> dict[str, Any]:
    _uint(request_id, name="request_id")
    if not isinstance(result, Mapping):
        raise TypeError("result must be a mapping")
    return {
        "version": CONTROL_PROTOCOL_VERSION,
        "request_id": request_id,
        "ok": True,
        "result": copy.deepcopy(dict(result)),
    }


def failure_response(request_id: int, error: ControlStateError) -> dict[str, Any]:
    _uint(request_id, name="request_id")
    if not isinstance(error, ControlStateError):
        raise TypeError("error must be a ControlStateError")
    return {
        "version": CONTROL_PROTOCOL_VERSION,
        "request_id": request_id,
        "ok": False,
        "error": {"code": error.code, "message": error.message},
    }


def validate_control_response(
    value: Any,
    *,
    request_id: int,
    method: str,
) -> dict[str, Any]:
    expected_request_id = _uint(request_id, name="request_id")
    if method not in CONTROL_METHODS:
        raise ValueError("method is unsupported")
    if type(value) is not dict:
        raise ControlProtocolError("control_invalid_message")
    ok = value.get("ok")
    fields = (
        {"version", "request_id", "ok", "result"}
        if ok is True
        else {
            "version",
            "request_id",
            "ok",
            "error",
        }
    )
    obj = _exact_object(value, fields=fields, context="response")
    if (
        obj["version"] != CONTROL_PROTOCOL_VERSION
        or type(obj["version"]) is not int
        or obj["request_id"] != expected_request_id
        or type(obj["request_id"]) is not int
        or type(ok) is not bool
    ):
        raise ControlProtocolError("control_invalid_message")
    if ok:
        result = obj["result"]
        if type(result) is not dict:
            raise ControlProtocolError("control_invalid_message")
        _validate_result(method, result)
        return copy.deepcopy(result)
    error = _exact_object(obj["error"], fields={"code", "message"}, context="error")
    if (
        type(error["code"]) is not str
        or type(error["message"]) is not str
        or _REMOTE_ERRORS.get(error["code"]) != error["message"]
    ):
        raise ControlProtocolError("control_invalid_message")
    raise ControlRemoteError(error["code"], error["message"])


def _validate_result(method: str, result: dict[str, Any]) -> None:
    if method == "hello":
        obj = _exact_object(
            result,
            fields={"role", "protocol_version", "state"},
            context="hello result",
        )
        if (
            obj["role"] != "supervisor"
            or obj["protocol_version"] != CONTROL_PROTOCOL_VERSION
            or type(obj["protocol_version"]) is not int
        ):
            raise ControlProtocolError("control_invalid_message")
        _validate_public_state(obj["state"])
        return
    if method == "state.get":
        _validate_public_state(result)
        return
    if method == "transition.begin":
        obj = _exact_object(
            result,
            fields={"operation", "replayed"},
            context="begin result",
        )
        if type(obj["replayed"]) is not bool:
            raise ControlProtocolError("control_invalid_message")
        _validate_operation(obj["operation"])
        return
    obj = _exact_object(result, fields={"operation"}, context="transition result")
    _validate_operation(obj["operation"])


def _validate_public_state(value: Any) -> None:
    obj = _exact_object(
        value,
        fields={
            "configured",
            "profiles",
            "active",
            "transition",
            "operations",
            "target_available",
            "revision",
        },
        context="public state",
    )
    if type(obj["configured"]) is not bool or type(obj["target_available"]) is not bool:
        raise ControlProtocolError("control_invalid_message")
    _generation(obj["revision"])
    if type(obj["profiles"]) is not list or not 1 <= len(obj["profiles"]) <= MAX_PUBLIC_PROFILES:
        raise ControlProtocolError("control_invalid_message")
    try:
        profiles = _public_profiles(obj["profiles"])
    except (TypeError, ValueError) as exc:
        raise ControlProtocolError("control_invalid_message") from exc
    profile_ids = frozenset(profile["id"] for profile in profiles)
    active = obj["active"]
    if active is not None:
        active_obj = _exact_object(
            active,
            fields={"profile_id", "manifest", "generation", "switched_at"},
            context="active state",
        )
        active_profile_id = _profile_id(active_obj["profile_id"])
        if active_profile_id not in profile_ids:
            raise ControlProtocolError("control_invalid_message")
        _generation(active_obj["generation"])
        _validate_wire_timestamp(active_obj["switched_at"])
        if type(active_obj["manifest"]) is not dict:
            raise ControlProtocolError("control_invalid_message")
        try:
            canonical_json_bytes(active_obj["manifest"])
        except LabError as exc:
            raise ControlProtocolError("control_invalid_message") from exc
    if obj["target_available"] and active is None:
        raise ControlProtocolError("control_invalid_message")
    if obj["transition"] is not None:
        _validate_operation(obj["transition"])
    if type(obj["operations"]) is not list or len(obj["operations"]) > MAX_PUBLIC_OPERATION_HISTORY:
        raise ControlProtocolError("control_invalid_message")
    for operation in obj["operations"]:
        _validate_operation(operation)


def _validate_operation(value: Any) -> None:
    obj = _exact_object(
        value,
        fields={
            "operation_id",
            "client_request_id",
            "from_profile_id",
            "to_profile_id",
            "generation",
            "status",
            "phase",
            "requested_at",
            "updated_at",
            "completed_at",
            "elapsed_ms",
            "stage_history",
            "error_code",
            "rollback_code",
            "target_available",
        },
        context="operation",
    )
    _operation_id(obj["operation_id"])
    if (
        type(obj["client_request_id"]) is not str
        or _CLIENT_REQUEST_ID_RE.fullmatch(obj["client_request_id"]) is None
    ):
        raise ControlProtocolError("control_invalid_message")
    if obj["from_profile_id"] is not None:
        _profile_id(obj["from_profile_id"])
    _profile_id(obj["to_profile_id"])
    _generation(obj["generation"])
    try:
        TransitionStatus(obj["status"])
        TransitionPhase(obj["phase"])
    except (TypeError, ValueError) as exc:
        raise ControlProtocolError("control_invalid_message") from exc
    for name in ("requested_at", "updated_at"):
        _validate_wire_timestamp(obj[name])
    if obj["completed_at"] is not None:
        _validate_wire_timestamp(obj["completed_at"])
    if type(obj["elapsed_ms"]) is not int or obj["elapsed_ms"] < 0:
        raise ControlProtocolError("control_invalid_message")
    if (
        type(obj["target_available"]) is not bool
        or type(obj["stage_history"]) is not list
        or not 1 <= len(obj["stage_history"]) <= MAX_STAGE_HISTORY
    ):
        raise ControlProtocolError("control_invalid_message")
    for name in ("error_code", "rollback_code"):
        if obj[name] is not None and (
            type(obj[name]) is not str or _SAFE_CODE_RE.fullmatch(obj[name]) is None
        ):
            raise ControlProtocolError("control_invalid_message")
    for stage in obj["stage_history"]:
        stage_obj = _exact_object(
            stage,
            fields={"phase", "started_at", "ended_at", "duration_ms"},
            context="stage",
        )
        try:
            TransitionPhase(stage_obj["phase"])
        except (TypeError, ValueError) as exc:
            raise ControlProtocolError("control_invalid_message") from exc
        _validate_wire_timestamp(stage_obj["started_at"])
        if stage_obj["ended_at"] is not None:
            _validate_wire_timestamp(stage_obj["ended_at"])
        if type(stage_obj["duration_ms"]) is not int or stage_obj["duration_ms"] < 0:
            raise ControlProtocolError("control_invalid_message")


class ControlServerSession:
    """Serve sequential requests while lifecycle work proceeds elsewhere."""

    def __init__(
        self,
        transport: Any,
        state: ModelControlState,
        *,
        frame_timeout_s: float = DEFAULT_CONTROL_IO_TIMEOUT_S,
    ) -> None:
        if not isinstance(state, ModelControlState):
            raise TypeError("state must be ModelControlState")
        self._transport = transport
        self._state = state
        self._frame_timeout_s = _positive_timeout(
            frame_timeout_s,
            name="frame_timeout_s",
        )
        self._hello_complete = False
        self._closed = False

    def serve_one(self) -> str:
        try:
            return self._serve_one()
        except ControlProtocolError:
            self.close()
            raise

    def _serve_one(self) -> str:
        if self._closed:
            raise ControlProtocolError("control_eof")
        request = validate_control_request(
            receive_control_frame(
                self._transport,
                first_byte_timeout_s=None,
                frame_timeout_s=self._frame_timeout_s,
            )
        )
        if not self._hello_complete:
            if request.method != "hello":
                raise ControlProtocolError("control_invalid_message")
            self._hello_complete = True
            result = {
                "role": "supervisor",
                "protocol_version": CONTROL_PROTOCOL_VERSION,
                "state": self._state.snapshot(),
            }
            send_control_frame(
                self._transport,
                success_response(request.request_id, result),
                timeout_s=self._frame_timeout_s,
            )
            return request.method
        if request.method == "hello":
            raise ControlProtocolError("control_invalid_message")
        try:
            result = self._state.handle(request.method, request.params)
        except ControlStateError as exc:
            response = failure_response(request.request_id, exc)
        else:
            response = success_response(request.request_id, result)
        send_control_frame(
            self._transport,
            response,
            timeout_s=self._frame_timeout_s,
        )
        return request.method

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        _close_transport(self._transport)


class ControlClient:
    """Serialized strict client for the inherited supervisor capability."""

    def __init__(
        self,
        transport: Any,
        *,
        io_timeout_s: float = DEFAULT_CONTROL_IO_TIMEOUT_S,
    ) -> None:
        self._transport = transport
        self._io_timeout_s = _positive_timeout(io_timeout_s, name="io_timeout_s")
        self._lock = threading.Lock()
        self._next_request_id = 1
        self._hello_complete = False
        self._closed = False

    def hello(self) -> dict[str, Any]:
        return self._exchange("hello", {"role": "operator"})

    def request(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if method == "hello":
            raise ValueError("hello must use the hello method")
        return self._exchange(method, params)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        _close_transport(self._transport)

    def _exchange(
        self,
        method: str,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                raise ControlProtocolError("control_eof")
            if method == "hello":
                if self._hello_complete:
                    raise RuntimeError("control hello is already complete")
            elif not self._hello_complete:
                raise RuntimeError("control hello must complete before requests")
            request_id = self._next_request_id
            self._next_request_id += 1
            if self._next_request_id > MAX_CONTROL_REQUEST_ID:
                self._next_request_id = 1
            request = {
                "version": CONTROL_PROTOCOL_VERSION,
                "request_id": request_id,
                "method": method,
                "params": copy.deepcopy(dict(params)),
            }
            validate_control_request(request)
            try:
                send_control_frame(
                    self._transport,
                    request,
                    timeout_s=self._io_timeout_s,
                )
                response = receive_control_frame(
                    self._transport,
                    first_byte_timeout_s=self._io_timeout_s,
                    frame_timeout_s=self._io_timeout_s,
                )
                result = validate_control_response(
                    response,
                    request_id=request_id,
                    method=method,
                )
                if method == "hello":
                    self._hello_complete = True
                return result
            except ControlProtocolError:
                self._closed = True
                _close_transport(self._transport)
                raise
            except ControlRemoteError:
                raise


def _exact_object(value: Any, *, fields: set[str], context: str) -> dict[str, Any]:
    del context
    if type(value) is not dict or set(value) != fields:
        raise ControlProtocolError("control_invalid_message")
    return value


def _close_transport(transport: Any) -> None:
    close = getattr(transport, "close", None)
    if callable(close):
        try:
            close()
        except OSError:
            pass


def _positive_timeout(value: Any, *, name: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise TypeError(f"{name} must be a number")
    resolved = float(value)
    if not math.isfinite(resolved) or resolved <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return resolved


def _replace_transport_timeout(transport: Any, timeout_s: float | None) -> Any:
    getter = getattr(transport, "gettimeout", None)
    setter = getattr(transport, "settimeout", None)
    if not callable(getter) or not callable(setter):
        return _NO_TRANSPORT_TIMEOUT
    try:
        previous = getter()
        setter(timeout_s)
    except OSError as exc:
        raise ControlProtocolError("control_transport_error") from exc
    return previous


def _set_transport_timeout(transport: Any, timeout_s: float | None) -> None:
    setter = getattr(transport, "settimeout", None)
    if not callable(setter):
        return
    try:
        setter(timeout_s)
    except OSError as exc:
        raise ControlProtocolError("control_transport_error") from exc


def _restore_transport_timeout(transport: Any, previous: Any) -> None:
    if previous is _NO_TRANSPORT_TIMEOUT:
        return
    setter = getattr(transport, "settimeout", None)
    if callable(setter):
        try:
            setter(previous)
        except OSError:
            pass


def _public_profiles(values: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if (
        isinstance(values, (str, bytes))
        or not isinstance(values, Sequence)
        or not 1 <= len(values) <= MAX_PUBLIC_PROFILES
    ):
        raise ValueError("profiles must be a non-empty bounded sequence")
    profiles: list[dict[str, Any]] = []
    identifiers: set[str] = set()
    for value in values:
        if not isinstance(value, Mapping):
            raise TypeError("public profile must be a mapping")
        profile = dict(value)
        if set(profile) != {
            "id",
            "label",
            "agent",
            "environment",
            "managed_worker",
            "qualification",
            "provider",
        }:
            raise ValueError("public profile shape is invalid")
        profile_id = profile["id"]
        if type(profile_id) is not str or _PROFILE_ID_RE.fullmatch(profile_id) is None:
            raise ValueError("public profile ID is invalid")
        if profile_id in identifiers:
            raise ValueError("public profile IDs must be unique")
        identifiers.add(profile_id)
        label = profile["label"]
        if (
            type(label) is not str
            or not 1 <= len(label) <= 80
            or label != label.strip()
            or not label.isprintable()
        ):
            raise ValueError("public profile label is invalid")
        if type(profile["agent"]) is not str or profile["agent"] not in _PUBLIC_AGENTS:
            raise ValueError("public profile agent is invalid")
        if (
            type(profile["environment"]) is not str
            or profile["environment"] not in _PUBLIC_ENVIRONMENTS
        ):
            raise ValueError("public profile environment is invalid")
        if type(profile["managed_worker"]) is not bool:
            raise ValueError("managed_worker must be a boolean")
        qualification = profile["qualification"]
        if type(qualification) is not str or qualification not in _PUBLIC_QUALIFICATIONS:
            raise ValueError("profile qualification is invalid")
        if profile["provider"] is not None and type(profile["provider"]) is not dict:
            raise ValueError("profile provider must be an object or null")
        if profile["agent"] == "deterministic" and (
            profile["managed_worker"]
            or profile["provider"] is not None
            or qualification != "built_in"
        ):
            raise ValueError("deterministic public profile cannot manage a worker")
        if profile["agent"] != "deterministic" and qualification == "built_in":
            raise ValueError("vLLM public profile qualification is invalid")
        if profile["managed_worker"] and (
            not profile["agent"].endswith("_vllm") or profile["provider"] is None
        ):
            raise ValueError("managed public profile requires provider provenance")
        try:
            canonical_json_bytes(profile)
        except LabError as exc:
            raise ValueError("public profile must be JSON serializable") from exc
        profiles.append(copy.deepcopy(profile))
    if len(canonical_json_bytes(profiles)) > CONTROL_PUBLIC_COMPONENT_LIMIT:
        raise ValueError("public profiles exceed the control-state size limit")
    return profiles


def _json_mapping(value: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise TypeError("value must be a mapping or None")
    rendered = copy.deepcopy(dict(value))
    try:
        encoded = canonical_json_bytes(rendered)
    except LabError as exc:
        raise ValueError("value must be JSON serializable") from exc
    if len(encoded) > CONTROL_PUBLIC_COMPONENT_LIMIT:
        raise ValueError("value exceeds the control-state size limit")
    return rendered


def _utc_timestamp(value: Any, *, name: str) -> str:
    if type(value) is not str or not value or len(value) > 64:
        raise ValueError(f"{name} must be a bounded UTC timestamp")
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a bounded UTC timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != dt.timedelta(0):
        raise ValueError(f"{name} must be a bounded UTC timestamp")
    return value


def _validate_wire_timestamp(value: Any) -> None:
    try:
        _utc_timestamp(value, name="timestamp")
    except ValueError as exc:
        raise ControlProtocolError("control_invalid_message") from exc


def _profile_id(value: Any) -> str:
    if type(value) is not str or _PROFILE_ID_RE.fullmatch(value) is None:
        raise ControlProtocolError("control_invalid_message")
    return value


def _operation_id(value: Any) -> str:
    if type(value) is not str or _OPERATION_ID_RE.fullmatch(value) is None:
        raise ControlProtocolError("control_invalid_message")
    return value


def _uint(value: Any, *, name: str) -> int:
    del name
    if type(value) is not int or not 0 <= value <= MAX_CONTROL_REQUEST_ID:
        raise ControlProtocolError("control_invalid_message")
    return value


def _generation(value: Any) -> int:
    return _uint(value, name="generation")


def _safe_public_code(value: Any, *, name: str) -> str:
    if type(value) is not str or _SAFE_CODE_RE.fullmatch(value) is None:
        raise ValueError(f"{name} is invalid")
    return value


__all__ = [
    "ABORT_REASON_CODES",
    "CONTROL_FRAME_LIMIT",
    "CONTROL_METHODS",
    "CONTROL_PROTOCOL_VERSION",
    "DEFAULT_CONTROL_IO_TIMEOUT_S",
    "IDEMPOTENCY_TTL_S",
    "MAX_CONTROL_REQUEST_ID",
    "MAX_IDEMPOTENCY_ENTRIES",
    "MAX_PUBLIC_OPERATION_HISTORY",
    "MAX_PUBLIC_PROFILES",
    "MAX_STAGE_HISTORY",
    "ControlClient",
    "ControlProtocolError",
    "ControlRemoteError",
    "ControlRequest",
    "ControlServerSession",
    "ControlStateError",
    "LifecycleCommand",
    "ModelControlState",
    "TransitionPhase",
    "TransitionStatus",
    "create_control_socketpair",
    "failure_response",
    "receive_control_frame",
    "send_control_frame",
    "success_response",
    "validate_control_request",
    "validate_control_response",
]
