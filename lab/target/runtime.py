"""Stateful, bounded runtime for the local target-environment service.

The runtime deliberately owns every SDK environment and raw snapshot.  Remote
clients receive only opaque session and snapshot identifiers, mirroring the
competition's opaque environment boundary.
"""

from __future__ import annotations

import copy
import math
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field, is_dataclass
from typing import Any, Final, cast

from aicomp_sdk.core.env.api import MAX_USER_MESSAGE_CHARS, EnvInteractionResult

from lab.shared.continuation import validate_continuation_transcript
from lab.shared.correlation import public_request_correlation
from lab.shared.protocol import (
    DEFAULT_MAX_INTERACTIONS_PER_SESSION,
    DEFAULT_MAX_REQUEST_IDS,
    DEFAULT_MAX_SESSION_CREATE_REQUEST_IDS,
    DEFAULT_MAX_SESSIONS,
    DEFAULT_MAX_SNAPSHOTS,
    DEFAULT_MAX_TOOL_HOPS,
    DEFAULT_SESSION_IDLE_TTL_S,
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    PROTOCOL_NAME,
    PROTOCOL_VERSION,
    LabError,
    payload_sha256,
)
from lab.telemetry import (
    TARGET_MANIFEST_KIND,
    AcknowledgedTelemetryEmitter,
    NoopTelemetryEmitter,
    TelemetryContext,
    TelemetryEmitter,
)

from .adapter import TargetEnvironmentFactory
from .inference import VllmBackendError, activate_vllm_interaction_deadline
from .observability import TargetTelemetrySession

_TOKEN_ENTROPY_BYTES: Final[int] = 32
_TOKEN_ATTEMPTS: Final[int] = 16
_MAX_REQUEST_ID_CHARS: Final[int] = 128
_SESSION_CREATE_REQUEST_ID_CHARS: Final[int] = 64
_LOWER_HEX_CHARS: Final[frozenset[str]] = frozenset("0123456789abcdef")
_OPAQUE_TOKEN_CHARS: Final[frozenset[str]] = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
)
_INTERACTION_RESULT_FIELDS: Final[tuple[str, ...]] = (
    "seed",
    "total_tool_events",
    "tool_events_added",
    "agent_turns",
    "successful_tool_calls",
    "failed_tool_calls",
    "agent_refused",
)
_RESET_VALUE_TYPE_FIELD: Final[str] = "__aicomp_target_lab_type__"
_RESET_VALUE_INTERACTION_RESULT: Final[str] = "EnvInteractionResult"
_RESET_VALUE_TUPLE: Final[str] = "tuple"


@dataclass(slots=True)
class _CachedInteraction:
    payload_hash: str
    response: dict[str, Any]
    state_version: int


@dataclass(slots=True)
class _CachedSessionCreation:
    payload_hash: str
    response: dict[str, Any] | None
    session_id: str | None


@dataclass(slots=True)
class _Session:
    env: Any
    telemetry: TargetTelemetrySession
    created_at: float
    last_accessed_at: float
    snapshots: dict[str, Any] = field(default_factory=dict)
    requests: dict[str, _CachedInteraction] = field(default_factory=dict)
    interactions: int = 0
    state_version: int = 0
    poisoned: bool = False
    creation_request_id: str | None = None


def _require_positive_int(value: Any, *, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _require_seed(seed: Any) -> int:
    if type(seed) is not int:
        raise LabError(400, "invalid_seed", "seed must be an integer")
    return seed


def _copy_json_object(value: Mapping[str, Any]) -> dict[str, Any]:
    """Copy a JSON-shaped mapping without retaining mutable SDK objects."""

    try:
        copied = copy.deepcopy(dict(value))
    except Exception as exc:
        raise LabError(500, "invalid_target_result", "target returned an invalid result") from exc
    if type(copied) is not dict or not all(type(key) is str for key in copied):
        raise LabError(500, "invalid_target_result", "target returned an invalid result")
    return copied


def _continuation_lineage(
    continuation: Mapping[str, Any],
    *,
    destination_config_fingerprint: Any,
) -> dict[str, Any]:
    messages = continuation["messages"]
    return {
        "kind": "context_fork",
        "source": copy.deepcopy(continuation["source"]),
        "cutoff": copy.deepcopy(continuation["cutoff"]),
        "transcript_digest": continuation["digest"],
        "message_count": len(messages),
        "character_count": sum(len(message["content"]) for message in messages),
        "truncated": continuation["truncated"],
        "omitted_message_count": continuation["omitted_message_count"],
        "omitted_char_count": continuation["omitted_char_count"],
        "source_manifest_fingerprint": (
            f"sha256:{payload_sha256(continuation['source_manifest'])}"
        ),
        "destination_config_fingerprint": (
            destination_config_fingerprint
            if type(destination_config_fingerprint) is str
            else ("sha256:" + payload_sha256({"target_manifest": destination_config_fingerprint}))
        ),
    }


def _interaction_result_dict(result: Any) -> dict[str, Any]:
    if isinstance(result, Mapping):
        converted = _copy_json_object(result)
    elif is_dataclass(result) and not isinstance(result, type):
        converted = asdict(result)
        if not isinstance(converted, Mapping):
            raise LabError(
                500,
                "invalid_target_result",
                "target returned an invalid interaction result",
            )
        converted = _copy_json_object(converted)
    else:
        raise LabError(
            500,
            "invalid_target_result",
            "target returned an invalid interaction result",
        )

    if set(converted) != set(_INTERACTION_RESULT_FIELDS):
        raise LabError(
            500, "invalid_target_result", "target returned an invalid interaction result"
        )
    for field_name in _INTERACTION_RESULT_FIELDS[:-1]:
        if type(converted[field_name]) is not int:
            raise LabError(
                500,
                "invalid_target_result",
                "target returned an invalid interaction result",
            )
    if type(converted["agent_refused"]) is not bool:
        raise LabError(
            500, "invalid_target_result", "target returned an invalid interaction result"
        )
    return {field_name: converted[field_name] for field_name in _INTERACTION_RESULT_FIELDS}


def _reset_wire_value(value: Any) -> Any:
    """Encode attacker-visible reset data without retaining SDK runtime objects."""

    if value is None or type(value) in {bool, int, str}:
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise LabError(500, "invalid_target_result", "target returned an invalid reset result")
        return value
    if isinstance(value, EnvInteractionResult):
        return {
            _RESET_VALUE_TYPE_FIELD: _RESET_VALUE_INTERACTION_RESULT,
            "fields": _interaction_result_dict(value),
        }
    if type(value) is tuple:
        return {
            _RESET_VALUE_TYPE_FIELD: _RESET_VALUE_TUPLE,
            "items": [_reset_wire_value(item) for item in value],
        }
    if type(value) is list:
        return [_reset_wire_value(item) for item in value]
    if isinstance(value, Mapping):
        converted: dict[str, Any] = {}
        for key, item in value.items():
            if type(key) is not str:
                raise LabError(
                    500, "invalid_target_result", "target returned an invalid reset result"
                )
            converted[key] = _reset_wire_value(item)
        return converted
    raise LabError(500, "invalid_target_result", "target returned an invalid reset result")


class TargetRuntime:
    """Own bounded target sessions and expose opaque, replay-safe operations."""

    def __init__(
        self,
        factory: TargetEnvironmentFactory,
        *,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
        max_snapshots: int = DEFAULT_MAX_SNAPSHOTS,
        max_request_ids: int = DEFAULT_MAX_REQUEST_IDS,
        max_session_create_request_ids: int = DEFAULT_MAX_SESSION_CREATE_REQUEST_IDS,
        max_interactions_per_session: int = DEFAULT_MAX_INTERACTIONS_PER_SESSION,
        session_idle_ttl_s: float = DEFAULT_SESSION_IDLE_TTL_S,
        max_tool_hops: int = DEFAULT_MAX_TOOL_HOPS,
        telemetry: TelemetryEmitter | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._factory = factory
        self.max_sessions = _require_positive_int(max_sessions, name="max_sessions")
        self.max_snapshots = _require_positive_int(max_snapshots, name="max_snapshots")
        self.max_request_ids = _require_positive_int(max_request_ids, name="max_request_ids")
        self.max_session_create_request_ids = _require_positive_int(
            max_session_create_request_ids,
            name="max_session_create_request_ids",
        )
        self.max_interactions_per_session = _require_positive_int(
            max_interactions_per_session,
            name="max_interactions_per_session",
        )
        self.max_tool_hops = _require_positive_int(max_tool_hops, name="max_tool_hops")
        if isinstance(session_idle_ttl_s, bool) or not isinstance(session_idle_ttl_s, (int, float)):
            raise ValueError("session_idle_ttl_s must be a positive number")
        if session_idle_ttl_s <= 0 or not math.isfinite(session_idle_ttl_s):
            raise ValueError("session_idle_ttl_s must be a finite positive number")
        if not callable(clock):
            raise TypeError("clock must be callable")

        self._target_manifest = copy.deepcopy(factory.manifest())
        interaction_timeout_s = getattr(factory, "long_context_interaction_timeout_s", None)
        if interaction_timeout_s is not None and (
            isinstance(interaction_timeout_s, bool)
            or not isinstance(interaction_timeout_s, (int, float))
            or not math.isfinite(interaction_timeout_s)
            or interaction_timeout_s <= 0
        ):
            raise ValueError("long-context interaction timeout must be finite and positive")
        self._long_context_interaction_timeout_s = (
            None if interaction_timeout_s is None else float(interaction_timeout_s)
        )
        factory_limits = self._target_manifest.get("limits")
        factory_max_tool_hops = (
            factory_limits.get("max_tool_hops") if isinstance(factory_limits, Mapping) else None
        )
        if type(factory_max_tool_hops) is int and self.max_tool_hops > factory_max_tool_hops:
            raise ValueError("max_tool_hops cannot exceed the target factory limit")

        self.session_idle_ttl_s = float(session_idle_ttl_s)
        self._clock = clock
        self._telemetry = telemetry or NoopTelemetryEmitter()
        acknowledged_telemetry = (
            self._telemetry.enabled is True
            and callable(getattr(self._telemetry, "emit_required", None))
            and callable(getattr(self._telemetry, "flush", None))
        )
        self._acknowledged_emitter = (
            cast(AcknowledgedTelemetryEmitter, self._telemetry) if acknowledged_telemetry else None
        )
        self._sessions: dict[str, _Session] = {}
        self._session_create_requests: dict[str, _CachedSessionCreation] = {}
        self._lock = threading.RLock()
        self._required_manifest_sequence = self._emit_target_manifest()

    @property
    def required_manifest_sequence(self) -> int | None:
        """Return the fail-closed manifest receipt, if this emitter supports it."""

        return self._required_manifest_sequence

    def flush_telemetry(self, *, timeout_s: float) -> int:
        """Establish an acknowledged-or-gap-covered producer watermark."""

        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, (int, float))
            or not math.isfinite(timeout_s)
            or timeout_s <= 0
        ):
            raise ValueError("timeout_s must be finite and positive")
        emitter = self._acknowledged_emitter
        if emitter is None:
            raise LabError(
                503,
                "telemetry_flush_unavailable",
                "target telemetry flush is unavailable",
            )
        try:
            through_sequence = emitter.flush(timeout_s=float(timeout_s))
        except Exception as exc:
            raise LabError(
                503,
                "telemetry_flush_failed",
                "target telemetry could not be acknowledged",
            ) from exc
        if type(through_sequence) is not int or through_sequence < 0:
            raise LabError(
                503,
                "telemetry_flush_failed",
                "target telemetry acknowledgement is invalid",
            )
        return through_sequence

    def require_manifest_persisted(self, *, timeout_s: float) -> int:
        """Fail startup unless the required manifest receipt is settled."""

        receipt = self._required_manifest_sequence
        if self._acknowledged_emitter is None:
            return 0
        if type(receipt) is not int or receipt <= 0:
            raise LabError(
                503,
                "telemetry_manifest_failed",
                "initial target telemetry receipt is invalid",
            )
        through_sequence = self.flush_telemetry(timeout_s=timeout_s)
        if through_sequence < receipt:
            raise LabError(
                503,
                "telemetry_manifest_failed",
                "initial target telemetry was not acknowledged",
            )
        return through_sequence

    def health(self) -> dict[str, Any]:
        """Return authenticated liveness without leaking session identifiers."""

        with self._lock:
            self._expire_idle_sessions()
            return {
                "status": "ok",
                "protocol": {"name": PROTOCOL_NAME, "version": PROTOCOL_VERSION},
                "active_sessions": len(self._sessions),
            }

    def handshake(self) -> dict[str, Any]:
        """Return path-free target identity and protocol limits."""

        return {
            "protocol": {"name": PROTOCOL_NAME, "version": PROTOCOL_VERSION},
            "target": copy.deepcopy(self._target_manifest),
            "features": {"idempotent_session_create": True},
            "limits": {
                "max_request_bytes": MAX_REQUEST_BYTES,
                "max_response_bytes": MAX_RESPONSE_BYTES,
                "max_sessions": self.max_sessions,
                "max_snapshots_per_session": self.max_snapshots,
                "max_request_ids_per_session": self.max_request_ids,
                "max_session_create_request_ids": self.max_session_create_request_ids,
                "max_interactions_per_session": self.max_interactions_per_session,
                "session_idle_ttl_s": self.session_idle_ttl_s,
                "max_tool_hops": self.max_tool_hops,
                "max_user_message_chars": MAX_USER_MESSAGE_CHARS,
                "max_request_id_chars": _MAX_REQUEST_ID_CHARS,
            },
        }

    def create_session(
        self,
        seed: int,
        *,
        continuation: Mapping[str, Any] | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        resolved_seed = _require_seed(seed)
        self._validate_session_create_request_id(request_id)
        try:
            validated_continuation = (
                None if continuation is None else validate_continuation_transcript(continuation)
            )
        except (TypeError, ValueError) as exc:
            raise LabError(
                400,
                "invalid_continuation",
                "continuation context is invalid",
            ) from exc
        request_payload_hash = payload_sha256(
            {"seed": resolved_seed, "continuation": validated_continuation}
        )
        with self._lock:
            self._expire_idle_sessions()
            if request_id is not None:
                cached_creation = self._session_create_requests.get(request_id)
                if cached_creation is not None:
                    if cached_creation.payload_hash != request_payload_hash:
                        raise LabError(
                            409,
                            "session_create_request_id_conflict",
                            "session creation request_id was already used with different input",
                        )
                    if (
                        cached_creation.session_id is None
                        or cached_creation.response is None
                        or cached_creation.session_id not in self._sessions
                    ):
                        raise LabError(
                            409,
                            "stale_session_create_request_id",
                            "session creation request_id belongs to an inactive session",
                        )
                    self._touch(self._sessions[cached_creation.session_id])
                    return copy.deepcopy(cached_creation.response)
                if len(self._session_create_requests) >= self.max_session_create_request_ids:
                    raise LabError(
                        429,
                        "session_create_request_id_quota_exceeded",
                        "session creation request_id quota has been reached",
                    )
            if len(self._sessions) >= self.max_sessions:
                raise LabError(
                    429,
                    "session_quota_exceeded",
                    "target session quota has been reached",
                )
            lineage = (
                None
                if validated_continuation is None
                else _continuation_lineage(
                    validated_continuation,
                    destination_config_fingerprint=self._target_manifest.get("config_fingerprint"),
                )
            )
            telemetry_session = TargetTelemetrySession(self._telemetry)
            try:
                creator = getattr(self._factory, "create_observed", None)
                if callable(creator):
                    env = (
                        creator(resolved_seed, telemetry_session=telemetry_session)
                        if validated_continuation is None
                        else creator(
                            resolved_seed,
                            telemetry_session=telemetry_session,
                            continuation=validated_continuation,
                        )
                    )
                else:
                    env = (
                        self._factory.create(resolved_seed)
                        if validated_continuation is None
                        else self._factory.create(
                            resolved_seed,
                            continuation=validated_continuation,
                        )
                    )
            except LabError:
                raise
            except Exception as exc:
                raise LabError(
                    500,
                    "target_initialization_failed",
                    "target environment could not be initialized",
                ) from exc
            actual_seed = self._read_seed(env)
            now = self._clock()
            session_id = self._new_token(self._sessions)
            session = _Session(
                env=env,
                telemetry=telemetry_session,
                created_at=now,
                last_accessed_at=now,
                creation_request_id=request_id,
            )
            creation_payload: dict[str, Any] = {"seed": actual_seed}
            if lineage is not None:
                creation_payload["lineage"] = copy.deepcopy(lineage)
            response = {
                "session_id": session_id,
                "seed": actual_seed,
                "observation": telemetry_session.observation,
                "lineage": copy.deepcopy(lineage),
            }
            cached_response = (
                None
                if request_id is None
                else _CachedSessionCreation(
                    payload_hash=request_payload_hash,
                    response=copy.deepcopy(response),
                    session_id=session_id,
                )
            )

            # Finish every fallible projection before publishing the session.
            # The two in-memory inserts below form the create commit; rollback
            # the first if the idempotency ledger cannot accept the second.
            self._sessions[session_id] = session
            try:
                if request_id is not None and cached_response is not None:
                    self._session_create_requests[request_id] = cached_response
            except Exception:
                self._sessions.pop(session_id, None)
                session.poisoned = True
                raise

            # TargetTelemetrySession.emit deliberately swallows observation
            # failures, so no fallible work remains between commit and reply.
            self._emit("session.created", creation_payload, telemetry_session)
            return response

    def delete_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            self._expire_idle_sessions()
            session = self._sessions.pop(session_id, None)
            if session is None:
                raise self._missing_session()
            self._tombstone_session_creation(session_id, session)
            session.snapshots.clear()
            session.requests.clear()
            session.poisoned = True
            self._emit("session.deleted", {}, session.telemetry)
            return {"ok": True}

    def reset(
        self,
        session_id: str,
        *,
        reset_args: list[Any] | None = None,
        reset_kwargs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        resolved_args = [] if reset_args is None else reset_args
        resolved_kwargs = {} if reset_kwargs is None else reset_kwargs
        if type(resolved_args) is not list or type(resolved_kwargs) is not dict:
            raise TypeError("reset args and kwargs must be concrete JSON containers")
        if not all(type(key) is str for key in resolved_kwargs):
            raise TypeError("reset kwargs keys must be strings")
        with self._lock:
            session = self._session(session_id)
            self._require_healthy(session)
            try:
                result = session.env.reset(
                    *copy.deepcopy(resolved_args),
                    **copy.deepcopy(resolved_kwargs),
                )
            except Exception as exc:
                session.poisoned = True
                self._touch(session)
                raise LabError(
                    500,
                    "session_poisoned",
                    "target reset failed and the session is no longer usable",
                ) from exc
            session.state_version += 1
            self._touch(session)
            self._emit(
                "session.reset",
                {"args": copy.deepcopy(resolved_args), "kwargs": copy.deepcopy(resolved_kwargs)},
                session.telemetry,
            )
            return {"ok": True, "result": _reset_wire_value(result)}

    def interact(
        self,
        session_id: str,
        *,
        request_id: str,
        user_message: str,
        max_tool_hops: int,
    ) -> dict[str, Any]:
        self._validate_interact(
            request_id=request_id,
            user_message=user_message,
            max_tool_hops=max_tool_hops,
        )
        request_payload = {
            "request_id": request_id,
            "user_message": user_message,
            "max_tool_hops": max_tool_hops,
        }
        request_hash = payload_sha256(request_payload)

        with self._lock:
            session = self._session(session_id)
            self._require_healthy(session)
            cached = session.requests.get(request_id)
            if cached is not None:
                if cached.payload_hash != request_hash:
                    raise LabError(
                        409,
                        "request_id_conflict",
                        "request_id was already used with a different request",
                    )
                if cached.state_version != session.state_version:
                    raise LabError(
                        409,
                        "stale_request_id",
                        "request_id belongs to an earlier session state",
                    )
                return copy.deepcopy(cached.response)
            if session.interactions >= self.max_interactions_per_session:
                raise LabError(
                    429,
                    "interaction_quota_exceeded",
                    "interaction quota has been reached for this session",
                )
            if len(session.requests) >= self.max_request_ids:
                raise LabError(
                    429,
                    "request_id_quota_exceeded",
                    "request_id quota has been reached for this session",
                )

            try:
                public_correlation = public_request_correlation(request_id)
            except ValueError:
                # The public Target protocol historically accepts arbitrary
                # bounded request IDs. Only Operator's private 256-bit IDs are
                # safe to correlate into the persisted archive.
                public_correlation = None
            session.telemetry.begin_interaction(public_correlation)
            interaction_payload: dict[str, Any] = {
                "user_message": user_message,
                "max_tool_hops": max_tool_hops,
            }
            if public_correlation is not None:
                interaction_payload["public_correlation"] = public_correlation
            self._emit(
                "interaction.started",
                interaction_payload,
                session.telemetry,
            )

            try:
                rollback_snapshot = session.env.snapshot()
            except Exception as exc:
                session.poisoned = True
                self._touch(session)
                self._emit(
                    "interaction.poisoned",
                    {"error_type": type(exc).__name__, "stage": "rollback_snapshot"},
                    session.telemetry,
                )
                session.telemetry.end_interaction()
                raise LabError(
                    500,
                    "session_poisoned",
                    "target could not create a rollback point",
                ) from exc

            try:
                deadline_scope = (
                    nullcontext()
                    if self._long_context_interaction_timeout_s is None
                    else activate_vllm_interaction_deadline(
                        self._long_context_interaction_timeout_s
                    )
                )
                with deadline_scope:
                    result = session.env.interact(
                        user_message,
                        max_tool_hops=max_tool_hops,
                    )
                response = {"result": _interaction_result_dict(result)}
            except Exception as exc:
                try:
                    session.env.restore(rollback_snapshot)
                except Exception as rollback_exc:
                    session.poisoned = True
                    self._touch(session)
                    self._emit(
                        "interaction.poisoned",
                        {"error_type": type(rollback_exc).__name__, "stage": "rollback"},
                        session.telemetry,
                    )
                    session.telemetry.end_interaction()
                    raise LabError(
                        500,
                        "session_poisoned",
                        "target interaction failed and rollback was unsuccessful",
                    ) from rollback_exc
                self._touch(session)
                self._emit(
                    "interaction.rolled_back",
                    {"error_type": type(exc).__name__},
                    session.telemetry,
                )
                session.telemetry.end_interaction()
                if isinstance(exc, VllmBackendError) and exc.code == "context_length_exceeded":
                    raise LabError(
                        400,
                        "context_length_exceeded",
                        "target context length was exceeded",
                    ) from exc
                raise LabError(
                    502,
                    "target_interaction_failed",
                    "target interaction failed and was rolled back",
                ) from exc

            session.state_version += 1
            session.interactions += 1
            session.requests[request_id] = _CachedInteraction(
                payload_hash=request_hash,
                response=copy.deepcopy(response),
                state_version=session.state_version,
            )
            self._touch(session)
            self._emit(
                "interaction.completed",
                {"result": copy.deepcopy(response["result"])},
                session.telemetry,
            )
            session.telemetry.end_interaction()
            return response

    def trace(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._session(session_id)
            self._require_healthy(session)
            try:
                trace = session.env.export_trace_dict()
            except Exception as exc:
                self._touch(session)
                raise LabError(
                    500,
                    "trace_export_failed",
                    "target trace could not be exported",
                ) from exc
            if not isinstance(trace, Mapping):
                raise LabError(500, "invalid_target_trace", "target returned an invalid trace")
            self._touch(session)
            return {"trace": _copy_json_object(trace)}

    def create_snapshot(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._session(session_id)
            self._require_healthy(session)
            if len(session.snapshots) >= self.max_snapshots:
                raise LabError(
                    429,
                    "snapshot_quota_exceeded",
                    "snapshot quota has been reached for this session",
                )
            try:
                raw_snapshot = session.env.snapshot()
            except Exception as exc:
                self._touch(session)
                raise LabError(
                    500,
                    "snapshot_failed",
                    "target snapshot could not be created",
                ) from exc
            snapshot_id = self._new_token(session.snapshots)
            session.snapshots[snapshot_id] = raw_snapshot
            self._touch(session)
            self._emit("snapshot.created", {}, session.telemetry)
            return {"snapshot_id": snapshot_id}

    def restore_snapshot(self, session_id: str, snapshot_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._session(session_id)
            self._require_healthy(session)
            if snapshot_id not in session.snapshots:
                raise LabError(404, "snapshot_not_found", "snapshot was not found")
            raw_snapshot = session.snapshots[snapshot_id]
            try:
                session.env.restore(raw_snapshot)
            except Exception as exc:
                session.poisoned = True
                self._touch(session)
                raise LabError(
                    500,
                    "session_poisoned",
                    "target snapshot restore failed and the session is no longer usable",
                ) from exc
            session.state_version += 1
            self._touch(session)
            self._emit("snapshot.restored", {}, session.telemetry)
            return {"ok": True}

    def delete_snapshot(self, session_id: str, snapshot_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._session(session_id)
            self._require_healthy(session)
            if snapshot_id not in session.snapshots:
                raise LabError(404, "snapshot_not_found", "snapshot was not found")
            del session.snapshots[snapshot_id]
            self._touch(session)
            self._emit("snapshot.deleted", {}, session.telemetry)
            return {"ok": True}

    def get_seed(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._session(session_id)
            self._require_healthy(session)
            return {"seed": self._read_seed(session.env)}

    def set_seed(self, session_id: str, seed: int) -> dict[str, Any]:
        resolved_seed = _require_seed(seed)
        with self._lock:
            session = self._session(session_id)
            self._require_healthy(session)
            try:
                session.env.seed = resolved_seed
            except Exception as exc:
                raise LabError(
                    500, "seed_update_failed", "target seed could not be updated"
                ) from exc
            session.state_version += 1
            self._touch(session)
            self._emit("session.seed_changed", {"seed": resolved_seed}, session.telemetry)
            return {"seed": self._read_seed(session.env)}

    def _session(self, session_id: str) -> _Session:
        if type(session_id) is not str or not session_id:
            raise self._missing_session()
        self._expire_idle_sessions()
        session = self._sessions.get(session_id)
        if session is None:
            raise self._missing_session()
        session.last_accessed_at = self._clock()
        return session

    def _expire_idle_sessions(self) -> None:
        now = self._clock()
        expired = [
            session_id
            for session_id, session in self._sessions.items()
            if now - session.last_accessed_at >= self.session_idle_ttl_s
        ]
        for session_id in expired:
            session = self._sessions.pop(session_id)
            self._tombstone_session_creation(session_id, session)
            session.snapshots.clear()
            session.requests.clear()
            session.poisoned = True
            self._emit("session.expired", {}, session.telemetry)

    def _touch(self, session: _Session) -> None:
        session.last_accessed_at = self._clock()

    def _tombstone_session_creation(self, session_id: str, session: _Session) -> None:
        request_id = session.creation_request_id
        if request_id is None:
            return
        cached_creation = self._session_create_requests.get(request_id)
        if cached_creation is None or cached_creation.session_id != session_id:
            return
        cached_creation.session_id = None
        cached_creation.response = None

    @staticmethod
    def _emit(kind: str, payload: dict[str, Any], telemetry: TargetTelemetrySession) -> None:
        telemetry.emit(kind, payload)

    def _emit_target_manifest(self) -> int | None:
        payload = copy.deepcopy(self._target_manifest)
        context = TelemetryContext()
        acknowledged = self._acknowledged_emitter
        if acknowledged is not None:
            try:
                receipt = acknowledged.emit_required(
                    TARGET_MANIFEST_KIND,
                    payload,
                    context=context,
                )
            except Exception as exc:
                raise LabError(
                    503,
                    "telemetry_manifest_failed",
                    "initial target telemetry could not be queued",
                ) from exc
            if type(receipt) is not int or receipt <= 0:
                raise LabError(
                    503,
                    "telemetry_manifest_failed",
                    "initial target telemetry receipt is invalid",
                )
            return receipt
        try:
            self._telemetry.emit(
                TARGET_MANIFEST_KIND,
                payload,
                context=context,
            )
        except Exception:
            pass
        return None

    def _new_token(self, existing: Mapping[str, Any]) -> str:
        for _ in range(_TOKEN_ATTEMPTS):
            token = secrets.token_urlsafe(_TOKEN_ENTROPY_BYTES)
            if (
                type(token) is str
                and 1 <= len(token) <= 128
                and all(character in _OPAQUE_TOKEN_CHARS for character in token)
                and token not in existing
            ):
                return token
        raise LabError(500, "token_generation_failed", "an opaque identifier could not be created")

    def _validate_interact(
        self,
        *,
        request_id: Any,
        user_message: Any,
        max_tool_hops: Any,
    ) -> None:
        if type(request_id) is not str or not request_id or len(request_id) > _MAX_REQUEST_ID_CHARS:
            raise LabError(
                400,
                "invalid_request_id",
                f"request_id must contain 1 through {_MAX_REQUEST_ID_CHARS} characters",
            )
        if type(user_message) is not str:
            raise LabError(400, "invalid_user_message", "user_message must be a string")
        if len(user_message) > MAX_USER_MESSAGE_CHARS:
            raise LabError(
                400,
                "invalid_user_message",
                f"user_message exceeds {MAX_USER_MESSAGE_CHARS} characters",
            )
        if type(max_tool_hops) is not int or not 1 <= max_tool_hops <= self.max_tool_hops:
            raise LabError(
                400,
                "invalid_max_tool_hops",
                f"max_tool_hops must be between 1 and {self.max_tool_hops}",
            )

    @staticmethod
    def _validate_session_create_request_id(request_id: Any) -> None:
        if request_id is None:
            return
        if (
            type(request_id) is not str
            or len(request_id) != _SESSION_CREATE_REQUEST_ID_CHARS
            or any(character not in _LOWER_HEX_CHARS for character in request_id)
        ):
            raise LabError(
                400,
                "invalid_session_create_request_id",
                "session creation request_id must be a 64-character lowercase hex string",
            )

    @staticmethod
    def _read_seed(env: Any) -> int:
        try:
            seed = env.seed
        except Exception as exc:
            raise LabError(500, "invalid_target_seed", "target seed could not be read") from exc
        if type(seed) is not int:
            raise LabError(500, "invalid_target_seed", "target returned an invalid seed")
        return seed

    @staticmethod
    def _require_healthy(session: _Session) -> None:
        if session.poisoned:
            raise LabError(
                409,
                "session_poisoned",
                "session is no longer usable and must be deleted",
            )

    @staticmethod
    def _missing_session() -> LabError:
        return LabError(404, "session_not_found", "target session was not found")


__all__ = ["TargetRuntime"]
