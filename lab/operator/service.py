"""Pure conversation-domain service for the local Operator gateway.

The service coordinates high-level target-client ports.  It deliberately has
no dependency on the target runtime, Observer store, HTTP server, or browser
types, which keeps control credentials and raw target identifiers out of its
public serialization surface.
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import hmac
import secrets
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from lab.shared.archive_snapshot import decode_archive_snapshot_envelope
from lab.shared.continuation import validate_continuation_transcript
from lab.shared.correlation import public_request_correlation
from lab.shared.protocol import (
    MAX_RESPONSE_BYTES,
    LabError,
    canonical_json_bytes,
    encode_json_object,
)

_MAX_SEED = 2**31
_MAX_CONTINUATION_REQUESTS_PER_OWNER = 128
MAX_CLIENT_MESSAGE_ID_CHARS = 128
MAX_USER_MESSAGE_CHARS = 2_000
_CLEANUP_TIMEOUT_S = 1.0
# Deferred disposal records a policy, not a mode.  The mode a conversation
# needs can only be known once its in-flight attempt has settled, because an
# ambiguous outcome must never be released with a synchronous target DELETE.
_DISPOSE_FORCED_ABANDON = "abandon"
_DISPOSE_BY_STATE = "auto"
_AMBIGUOUS_REMOTE_CODES = frozenset(
    {
        "invalid_remote_response",
        "remote_response_too_large",
        "remote_timeout",
        "remote_transport_error",
    }
)
_CONTINUATION_CREATING = "creating"
_CONTINUATION_RETRY_REQUIRED = "retry_required"
_CONTINUATION_ACTIVE = "active"
_CONTINUATION_TOMBSTONE = "tombstone"
_RETRYABLE_SESSION_CREATE_CODES = frozenset(
    {
        "session_quota_exceeded",
        "target_initialization_failed",
    }
)
_TERMINAL_SESSION_CREATE_CODES = frozenset(
    {
        "session_create_request_id_conflict",
        "stale_session_create_request_id",
        "session_create_request_id_quota_exceeded",
    }
)


class OperatorError(LabError):
    """A safe Operator-domain error suitable for an HTTP error envelope."""


class InteractionResultPort(Protocol):
    """Counters returned by one target interaction."""

    seed: int
    total_tool_events: int
    tool_events_added: int
    agent_turns: int
    successful_tool_calls: int
    failed_tool_calls: int
    agent_refused: bool


class TargetSessionPort(Protocol):
    """Narrow target session surface consumed by the Operator."""

    seed: int

    @property
    def observation(self) -> Mapping[str, str] | None: ...

    def interact_with_request_id(
        self,
        content: str,
        *,
        request_id: str,
    ) -> InteractionResultPort: ...

    def export_trace_dict(self) -> dict[str, Any]: ...

    def close(self, *, timeout_s: float | None = None) -> None: ...

    def abandon(self) -> None: ...


class TargetClientPort(Protocol):
    """Factory for fresh target sessions."""

    @property
    def supports_idempotent_session_create(self) -> bool: ...

    def create_session(
        self,
        seed: int,
        *,
        continuation: Mapping[str, Any] | None = None,
        request_id: str | None = None,
    ) -> TargetSessionPort: ...


@dataclass(slots=True)
class _Message:
    content: str
    target_request_id: str
    created_at: str
    public_correlation: str
    target_manifest: dict[str, Any] | None
    baseline_trace: dict[str, Any] | None = None
    response: dict[str, Any] | None = None
    status: str = "running"
    settled_at: str | None = None
    persistence_state: str = "unconfirmed"
    attribution_state: str = "public_correlation"


@dataclass(slots=True)
class _Conversation:
    owner_id: str
    conversation_id: str
    seed: int
    session: TargetSessionPort
    observation: dict[str, str] | None
    created_at: str
    target_manifest: dict[str, Any] | None
    continuation: dict[str, Any] | None = None
    messages: dict[str, _Message] = field(default_factory=dict)
    in_flight: bool = False
    dispose_after_in_flight: str | None = None
    unavailable: bool = False


@dataclass(slots=True)
class _ContinuationRequest:
    source: tuple[str, str]
    source_snapshot: str | None
    requested_seed: int | None
    resolved_seed: int
    transcript: dict[str, Any] | None
    target_request_id: str | None
    target_binding_generation: int
    state: str = _CONTINUATION_CREATING
    conversation_id: str | None = None


class OperatorService:
    """Coordinate one active target conversation per authenticated owner."""

    def __init__(
        self,
        target_client: TargetClientPort,
        *,
        conversation_id_factory: Callable[[], str] | None = None,
        target_request_id_factory: Callable[[], str] | None = None,
        seed_factory: Callable[[], int] | None = None,
        ambiguous_error_predicate: Callable[[Exception], bool] | None = None,
        target_manifest: Mapping[str, Any] | None = None,
        continuation_hmac_key: bytes | None = None,
        utc_now_factory: Callable[[], dt.datetime] | None = None,
    ) -> None:
        self._target_client = target_client
        inferred_manifest = (
            getattr(target_client, "manifest", None) if target_manifest is None else target_manifest
        )
        self._target_manifest = _copy_target_manifest(inferred_manifest)
        resolved_hmac_key = (
            secrets.token_bytes(32) if continuation_hmac_key is None else continuation_hmac_key
        )
        if type(resolved_hmac_key) is not bytes or len(resolved_hmac_key) < 32:
            raise ValueError("continuation_hmac_key must contain at least 32 bytes")
        self._continuation_hmac_key = resolved_hmac_key
        self._target_binding_generation = 0
        self._target_binding_fingerprint = _target_binding_fingerprint(self._target_manifest)
        self._conversation_id_factory = (
            conversation_id_factory
            if conversation_id_factory is not None
            else lambda: secrets.token_urlsafe(24)
        )
        self._target_request_id_factory = (
            target_request_id_factory
            if target_request_id_factory is not None
            else lambda: secrets.token_hex(32)
        )
        self._seed_factory = (
            seed_factory if seed_factory is not None else lambda: secrets.randbelow(_MAX_SEED)
        )
        self._ambiguous_error_predicate = (
            ambiguous_error_predicate
            if ambiguous_error_predicate is not None
            else _is_ambiguous_remote_error
        )
        self._utc_now_factory = (
            utc_now_factory if utc_now_factory is not None else lambda: dt.datetime.now(dt.UTC)
        )
        if not callable(self._utc_now_factory):
            raise TypeError("utc_now_factory must be callable")
        self._lock = threading.RLock()
        self._active_by_owner: dict[str, _Conversation] = {}
        self._retiring_by_owner: dict[str, set[int]] = {}
        # Owners that logged out while a strict model transition was holding
        # an unsafe/ambiguous session cannot be disposed until the old binding
        # is known to remain active.  Retain that ownership intent separately
        # so an aborted transition cannot expose an ownerless conversation.
        self._deferred_release_owners: set[str] = set()
        self._creating_owners: set[str] = set()
        self._cancelled_creates: set[str] = set()
        self._continuation_requests_by_owner: dict[
            str,
            dict[str, _ContinuationRequest],
        ] = {}
        self._model_transition_in_progress = False
        self._model_transition_retired = False
        self._model_transition_binding_changed = False
        self._target_available = True
        self._closed = False

    def create_conversation(
        self,
        owner_id: str,
        *,
        seed: int | None = None,
    ) -> dict[str, Any]:
        """Create a fresh active conversation for *owner_id*."""

        owner = _identifier(owner_id, field_name="owner_id")
        resolved_seed = self._seed_factory() if seed is None else seed
        if type(resolved_seed) is not int or not 0 <= resolved_seed < _MAX_SEED:
            raise OperatorError(400, "invalid_seed", "seed must be a 31-bit non-negative integer")

        with self._lock:
            self._require_work_available()
            self._require_no_pending_continuation_locked(owner)
            if self._owner_cleanup_pending_locked(owner):
                raise OperatorError(
                    409,
                    "owner_cleanup_pending",
                    "the previous conversation is still being released",
                )
            if owner in self._creating_owners:
                raise OperatorError(
                    409,
                    "conversation_operation_in_progress",
                    "a conversation operation is already in progress",
                )
            previous = self._active_by_owner.get(owner)
            if previous is not None:
                if previous.in_flight:
                    raise OperatorError(
                        409,
                        "conversation_in_flight",
                        "the active conversation is processing a message",
                    )
                self._active_by_owner.pop(owner, None)
            self._creating_owners.add(owner)
            target_client = self._target_client
            target_manifest = copy.deepcopy(self._target_manifest)

        if previous is not None:
            _dispose_session(previous.session, _conversation_cleanup_mode(previous))

        session: TargetSessionPort | None = None
        try:
            session = target_client.create_session(resolved_seed)
            conversation_id = _generated_conversation_id(self._conversation_id_factory())
            conversation = _Conversation(
                owner_id=owner,
                conversation_id=conversation_id,
                seed=resolved_seed,
                session=session,
                observation=_copy_observation(session.observation),
                created_at=self._timestamp(),
                target_manifest=target_manifest,
            )
        except Exception as exc:
            if session is not None:
                _best_effort_close(session)
            with self._lock:
                self._creating_owners.discard(owner)
                self._cancelled_creates.discard(owner)
            raise OperatorError(
                502,
                "target_session_create_failed",
                "target session could not be created",
            ) from exc

        cancelled = False
        with self._lock:
            if (
                self._closed
                or self._model_transition_in_progress
                or not self._target_available
                or owner in self._cancelled_creates
            ):
                cancelled = True
            elif any(
                active.conversation_id == conversation_id
                for active in self._active_by_owner.values()
            ):
                cancelled = True
            else:
                self._active_by_owner[owner] = conversation
                self._creating_owners.discard(owner)
                self._cancelled_creates.discard(owner)
                return self._serialize(conversation)

        if cancelled:
            self._dispose_cancelled_candidate(owner, session)
            raise OperatorError(
                409,
                "conversation_creation_cancelled",
                "conversation creation was cancelled",
            )
        raise AssertionError("unreachable")

    def continue_conversation(
        self,
        owner_id: str,
        *,
        client_request_id: str,
        continuation: Mapping[str, Any],
        seed: int | None = None,
        source_snapshot: str | None = None,
    ) -> dict[str, Any]:
        """Create a fresh context-only branch from one immutable archive scope.

        The archived transcript is never replayed through ``interact``.  The
        Target receives it only through its structured session-creation seam,
        which leaves the child environment's tools and execution state fresh.
        """

        owner = _identifier(owner_id, field_name="owner_id")
        request_id = _client_continuation_request_id(client_request_id)
        try:
            transcript = validate_continuation_transcript(continuation)
        except (TypeError, ValueError) as exc:
            raise OperatorError(
                400,
                "invalid_continuation",
                "continuation transcript is invalid",
            ) from exc
        requested_seed = _continuation_seed(seed)
        source = _continuation_source(transcript["source"])
        resolved_source_snapshot = _continuation_source_snapshot(source_snapshot)

        with self._lock:
            replay = self._continuation_replay_locked(
                owner,
                request_id,
                source=source,
                source_snapshot=resolved_source_snapshot,
                requested_seed=requested_seed,
            )
            if replay is not None:
                return replay
            self._require_work_available()
            if not self._continuation_available_locked():
                raise OperatorError(
                    503,
                    "continuation_unavailable",
                    "the Target cannot safely create a continuation",
                )
            if self._owner_cleanup_pending_locked(owner):
                raise OperatorError(
                    409,
                    "owner_cleanup_pending",
                    "the previous conversation is still being released",
                )
            if owner in self._creating_owners:
                raise OperatorError(
                    409,
                    "conversation_operation_in_progress",
                    "a conversation operation is already in progress",
                )
            previous = self._active_by_owner.get(owner)
            if previous is not None:
                if previous.in_flight:
                    raise OperatorError(
                        409,
                        "conversation_in_flight",
                        "the active conversation is processing a message",
                    )
                if previous.unavailable:
                    raise OperatorError(
                        409,
                        "conversation_unavailable",
                        "the conversation can no longer process messages",
                    )
                if any(message.status == "ambiguous" for message in previous.messages.values()):
                    raise OperatorError(
                        409,
                        "ambiguous_message_pending",
                        "the ambiguous message must be resolved before continuing",
                    )

            requests = self._continuation_requests_by_owner.get(owner)
            continuation_request = None if requests is None else requests.get(request_id)
            if continuation_request is None:
                was_retry = False
                resolved_seed = self._seed_factory() if requested_seed is None else requested_seed
                if type(resolved_seed) is not int or not 0 <= resolved_seed < _MAX_SEED:
                    raise OperatorError(
                        400,
                        "invalid_seed",
                        "seed must be a 31-bit non-negative integer",
                    )
                target_create_request_id = self._continuation_target_request_id_locked(
                    owner,
                    request_id,
                    resolved_source_snapshot,
                )
                continuation_request = _ContinuationRequest(
                    source=source,
                    source_snapshot=resolved_source_snapshot,
                    requested_seed=requested_seed,
                    resolved_seed=resolved_seed,
                    transcript=copy.deepcopy(transcript),
                    target_request_id=target_create_request_id,
                    target_binding_generation=self._target_binding_generation,
                )
                self._remember_continuation_request_locked(
                    owner,
                    request_id,
                    continuation_request,
                )
            else:
                was_retry = True
                if (
                    continuation_request.state != _CONTINUATION_RETRY_REQUIRED
                    or continuation_request.transcript is None
                    or continuation_request.target_request_id is None
                    or continuation_request.target_binding_generation
                    != self._target_binding_generation
                ):
                    raise OperatorError(
                        409,
                        "continuation_request_expired",
                        "the continuation request no longer identifies retryable state",
                    )
                transcript = copy.deepcopy(continuation_request.transcript)
                resolved_seed = continuation_request.resolved_seed
                target_create_request_id = continuation_request.target_request_id
                continuation_request.state = _CONTINUATION_CREATING
            self._creating_owners.add(owner)
            target_client = self._target_client
            target_manifest = copy.deepcopy(self._target_manifest)

        session: TargetSessionPort | None = None
        try:
            session = target_client.create_session(
                resolved_seed,
                continuation=transcript,
                request_id=target_create_request_id,
            )
            observation = _copy_observation(session.observation)
            if observation == transcript["source"]:
                raise OperatorError(
                    502,
                    "continuation_scope_reused",
                    "Target reused the archived observation scope",
                )
            conversation_id = _generated_conversation_id(self._conversation_id_factory())
            created_at = self._timestamp()
            conversation = _Conversation(
                owner_id=owner,
                conversation_id=conversation_id,
                seed=resolved_seed,
                session=session,
                observation=observation,
                created_at=created_at,
                target_manifest=target_manifest,
                continuation=_continuation_projection(
                    transcript,
                    destination_manifest=target_manifest,
                    continued_at=created_at,
                ),
            )
        except Exception as exc:
            disposition = self._session_create_failure_disposition(
                exc,
                session_created=session is not None,
            )
            if session is not None:
                _best_effort_close(session)
            with self._lock:
                self._creating_owners.discard(owner)
                self._cancelled_creates.discard(owner)
                if disposition in {"ambiguous", "retryable"}:
                    continuation_request.state = _CONTINUATION_RETRY_REQUIRED
                else:
                    self._tombstone_continuation_request_locked(continuation_request)
            if disposition == "ambiguous":
                raise OperatorError(
                    502,
                    "target_session_create_ambiguous",
                    "target continuation creation is ambiguous; retry the same request",
                ) from exc
            if disposition == "retryable":
                raise OperatorError(
                    503,
                    "target_session_create_retryable",
                    "target continuation could not be created yet; retry the same request",
                ) from exc
            if disposition == "terminal" and was_retry:
                raise OperatorError(
                    409,
                    "continuation_retry_expired",
                    "the retained continuation can no longer be retried",
                ) from exc
            if isinstance(exc, OperatorError):
                raise
            raise OperatorError(
                502,
                "target_session_create_failed",
                "target continuation session could not be created",
            ) from exc

        cancelled = False
        replaced: _Conversation | None = None
        with self._lock:
            if (
                self._closed
                or self._model_transition_in_progress
                or not self._target_available
                or owner in self._cancelled_creates
                or self._active_by_owner.get(owner) is not previous
            ):
                cancelled = True
            elif any(
                active.conversation_id == conversation_id
                for active in self._active_by_owner.values()
            ):
                cancelled = True
            else:
                replaced = self._active_by_owner.pop(owner, None)
                if replaced is not None:
                    self._mark_retiring_locked(replaced)
                self._active_by_owner[owner] = conversation

        if cancelled:
            with self._lock:
                self._tombstone_continuation_request_locked(continuation_request)
            self._dispose_cancelled_candidate(owner, session)
            raise OperatorError(
                409,
                "conversation_creation_cancelled",
                "conversation creation was cancelled",
            )
        if replaced is not None:
            self._complete_disposal(
                replaced,
                _conversation_cleanup_mode(replaced),
            )

        candidate_cleanup = False
        response: dict[str, Any] | None = None
        with self._lock:
            if (
                self._closed
                or self._model_transition_in_progress
                or not self._target_available
                or owner in self._cancelled_creates
                or self._active_by_owner.get(owner) is not conversation
                or conversation.unavailable
            ):
                if self._active_by_owner.get(owner) is conversation:
                    self._active_by_owner.pop(owner, None)
                    self._mark_retiring_locked(conversation)
                    candidate_cleanup = True
                cancelled = True
            else:
                continuation_request.state = _CONTINUATION_ACTIVE
                continuation_request.conversation_id = conversation_id
                continuation_request.transcript = None
                continuation_request.target_request_id = None
                response = self._serialize(conversation)
            self._creating_owners.discard(owner)
            self._cancelled_creates.discard(owner)

        if candidate_cleanup:
            self._complete_disposal(
                conversation,
                _conversation_cleanup_mode(conversation),
            )
        if cancelled:
            raise OperatorError(
                409,
                "conversation_creation_cancelled",
                "conversation creation was cancelled",
            )
        if response is None:
            raise AssertionError("successful continuation response is unavailable")
        return response

    def replay_continuation(
        self,
        owner_id: str,
        *,
        client_request_id: str,
        source: Mapping[str, Any],
        seed: int | None = None,
        source_snapshot: str | None = None,
    ) -> dict[str, Any] | None:
        """Return an active idempotent result before any archive read.

        ``None`` means the request ID has not been observed for this owner.
        A retained request whose result is no longer active is a tombstone and
        must fail instead of recreating an old branch over newer work.
        """

        owner = _identifier(owner_id, field_name="owner_id")
        request_id = _client_continuation_request_id(client_request_id)
        requested_source = _continuation_source(source)
        requested_seed = _continuation_seed(seed)
        requested_snapshot = _continuation_source_snapshot(source_snapshot)
        with self._lock:
            return self._continuation_replay_locked(
                owner,
                request_id,
                source=requested_source,
                source_snapshot=requested_snapshot,
                requested_seed=requested_seed,
            )

    def current_conversation(self, owner_id: str) -> dict[str, Any] | None:
        """Return the browser-safe active conversation, if any."""

        owner = _identifier(owner_id, field_name="owner_id")
        with self._lock:
            conversation = self._active_by_owner.get(owner)
            return None if conversation is None else self._serialize(conversation)

    def target_manifest(self) -> dict[str, Any] | None:
        """Return the manifest paired with the current Target binding."""

        with self._lock:
            return copy.deepcopy(self._target_manifest)

    def target_available(self) -> bool:
        """Return whether new work can reach a known-live Target binding."""

        with self._lock:
            return self._target_available

    def continuation_available(self) -> bool:
        """Return whether the active Target can safely deduplicate branch creation."""

        with self._lock:
            return self._continuation_available_locked()

    def continuation_recovery(self, owner_id: str) -> dict[str, Any] | None:
        """Return browser-safe retry coordinates for one ambiguous branch create."""

        owner = _identifier(owner_id, field_name="owner_id")
        with self._lock:
            pending = self._pending_continuation_locked(owner)
            if pending is None:
                return None
            client_request_id, request = pending
            return {
                "status": (
                    "in_progress" if request.state == _CONTINUATION_CREATING else "retry_required"
                ),
                "client_request_id": client_request_id,
                "source": {
                    "run_id": request.source[0],
                    "session_id": request.source[1],
                    **(
                        {}
                        if request.source_snapshot is None
                        else {"snapshot": request.source_snapshot}
                    ),
                },
                "requested_seed": request.requested_seed,
            }

    def pending_continuation(
        self,
        owner_id: str,
        *,
        client_request_id: str,
        source: Mapping[str, Any],
        seed: int | None = None,
        source_snapshot: str | None = None,
    ) -> dict[str, Any] | None:
        """Return the sealed first-attempt transcript to the trusted gateway only."""

        owner = _identifier(owner_id, field_name="owner_id")
        request_id = _client_continuation_request_id(client_request_id)
        requested_source = _continuation_source(source)
        requested_seed = _continuation_seed(seed)
        requested_snapshot = _continuation_source_snapshot(source_snapshot)
        with self._lock:
            requests = self._continuation_requests_by_owner.get(owner)
            request = None if requests is None else requests.get(request_id)
            if request is None or request.state in {
                _CONTINUATION_ACTIVE,
                _CONTINUATION_TOMBSTONE,
            }:
                return None
            if (
                request.source != requested_source
                or request.source_snapshot != requested_snapshot
                or request.requested_seed != requested_seed
            ):
                raise OperatorError(
                    409,
                    "continuation_recovery_pending",
                    "the retained continuation must be retried with its original identity",
                )
            if request.state == _CONTINUATION_CREATING:
                raise OperatorError(
                    409,
                    "conversation_operation_in_progress",
                    "a conversation operation is already in progress",
                )
            if request.state != _CONTINUATION_RETRY_REQUIRED or request.transcript is None:
                raise OperatorError(
                    409,
                    "continuation_request_expired",
                    "the continuation request no longer identifies retryable state",
                )
            return copy.deepcopy(request.transcript)

    def delete_conversation(self, owner_id: str, conversation_id: str) -> None:
        """Close and forget one idle active conversation."""

        with self._lock:
            self._require_work_available()
            self._require_no_pending_continuation_locked(
                _identifier(owner_id, field_name="owner_id")
            )
            conversation = self._require_conversation(owner_id, conversation_id)
            if conversation.in_flight:
                raise OperatorError(
                    409,
                    "conversation_in_flight",
                    "the active conversation is processing a message",
                )
            self._active_by_owner.pop(conversation.owner_id, None)
            self._mark_retiring_locked(conversation)
        self._complete_disposal(
            conversation,
            _conversation_cleanup_mode(conversation),
        )

    def logout(self, owner_id: str) -> None:
        """Release all state owned by one logged-out authentication session."""

        self._release_owner(owner_id)

    def expire(self, owner_id: str) -> None:
        """Release all state owned by one expired authentication session."""

        self._release_owner(owner_id)

    def shutdown(self) -> None:
        """Stop accepting work and safely release every active session."""

        idle: list[tuple[TargetSessionPort, str]] = []
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._model_transition_in_progress = True
            self._cancelled_creates.update(self._creating_owners)
            conversations = tuple(self._active_by_owner.values())
            self._active_by_owner.clear()
            self._deferred_release_owners.clear()
            self._continuation_requests_by_owner.clear()
            for conversation in conversations:
                if conversation.in_flight:
                    # Process shutdown must not block behind a synchronous
                    # DELETE, so this path forces abandonment regardless of the
                    # conversation's own state.
                    conversation.dispose_after_in_flight = _DISPOSE_FORCED_ABANDON
                    self._mark_retiring_locked(conversation)
                else:
                    idle.append(
                        (
                            conversation.session,
                            _conversation_cleanup_mode(conversation),
                        )
                    )
        for session, cleanup_mode in idle:
            _dispose_session(session, cleanup_mode)

    def _release_owner(self, owner_id: str) -> None:
        owner = _identifier(owner_id, field_name="owner_id")
        with self._lock:
            self._continuation_requests_by_owner.pop(owner, None)
            if owner in self._creating_owners:
                self._cancelled_creates.add(owner)
            conversation = self._active_by_owner.get(owner)
            if conversation is None:
                return
            if conversation.in_flight:
                self._active_by_owner.pop(owner, None)
                conversation.dispose_after_in_flight = _DISPOSE_BY_STATE
                self._mark_retiring_locked(conversation)
                return
            if self._model_transition_in_progress:
                if _conversation_cleanup_mode(conversation) != "close":
                    conversation.unavailable = True
                    self._deferred_release_owners.add(owner)
                    return
                try:
                    conversation.session.close(timeout_s=_CLEANUP_TIMEOUT_S)
                except Exception:
                    conversation.unavailable = True
                    self._deferred_release_owners.add(owner)
                    return
                self._active_by_owner.pop(owner, None)
                return
            self._active_by_owner.pop(owner, None)
            self._mark_retiring_locked(conversation)
        self._complete_disposal(
            conversation,
            _conversation_cleanup_mode(conversation),
        )

    def observation(self, owner_id: str, conversation_id: str) -> dict[str, str] | None:
        """Return internal telemetry correlation for the trusted gateway."""

        with self._lock:
            conversation = self._require_conversation(owner_id, conversation_id)
            return copy.deepcopy(conversation.observation)

    def send_message(
        self,
        owner_id: str,
        conversation_id: str,
        *,
        client_message_id: str,
        content: str,
    ) -> dict[str, Any]:
        """Run one interaction and return a browser-safe public trace delta."""

        return self._send(
            owner_id,
            conversation_id,
            client_message_id=client_message_id,
            content=content,
            retry=False,
        )

    def retry_message(
        self,
        owner_id: str,
        conversation_id: str,
        *,
        client_message_id: str,
        content: str,
    ) -> dict[str, Any]:
        """Explicitly retry one interaction whose outcome was ambiguous."""

        return self._send(
            owner_id,
            conversation_id,
            client_message_id=client_message_id,
            content=content,
            retry=True,
        )

    def prepare_model_transition(self) -> None:
        """Acquire the global work gate for one supervisor-owned model transition.

        The call is deliberately non-blocking.  A controller must retry only
        after every session create and interaction has settled.
        """

        with self._lock:
            self._require_running()
            if self._model_transition_in_progress:
                raise OperatorError(
                    409,
                    "model_transition_in_progress",
                    "a model transition is already in progress",
                )
            self._require_no_pending_continuation_locked()
            if (
                self._creating_owners
                or self._retiring_by_owner
                or any(conversation.in_flight for conversation in self._active_by_owner.values())
            ):
                raise OperatorError(
                    409,
                    "conversation_operation_in_progress",
                    "a conversation operation is already in progress",
                )
            self._model_transition_in_progress = True
            self._model_transition_retired = False
            self._model_transition_binding_changed = False

    def retire_conversations_for_model_transition(self) -> None:
        """Strictly close every idle Target session before a binding swap.

        Unlike ordinary owner cleanup, this method never turns a failed close
        into a successful local abandon.  A failed conversation remains
        visible as unavailable and the transition remains gated.
        """

        with self._lock:
            self._require_transition()
            if self._model_transition_binding_changed:
                raise OperatorError(
                    409,
                    "model_transition_invalid_state",
                    "the model transition is not in the requested state",
                )
            if self._creating_owners or any(
                conversation.in_flight for conversation in self._active_by_owner.values()
            ):
                raise OperatorError(
                    409,
                    "conversation_operation_in_progress",
                    "a conversation operation is already in progress",
                )
            for owner, conversation in tuple(self._active_by_owner.items()):
                if _conversation_cleanup_mode(conversation) != "close":
                    conversation.unavailable = True
                    raise OperatorError(
                        409,
                        "conversation_retirement_unsafe",
                        "a conversation must be settled before model transition",
                    )
                try:
                    conversation.session.close(timeout_s=_CLEANUP_TIMEOUT_S)
                except Exception as exc:
                    conversation.unavailable = True
                    raise OperatorError(
                        502,
                        "conversation_retirement_failed",
                        "a conversation could not be retired",
                    ) from exc
                self._active_by_owner.pop(owner, None)
            self._model_transition_retired = True

    def activate_model_target(
        self,
        target_client: TargetClientPort,
        target_manifest: Mapping[str, Any],
    ) -> None:
        """Atomically install one validated Target binding under the work gate."""

        manifest = _copy_target_manifest(target_manifest)
        if manifest is None:
            raise TypeError("target_manifest must be a mapping")
        if not callable(getattr(target_client, "create_session", None)):
            raise TypeError("target_client must provide create_session")
        with self._lock:
            self._require_transition()
            if (
                not self._model_transition_retired
                or self._active_by_owner
                or self._creating_owners
                or self._retiring_by_owner
                or self._model_transition_binding_changed
            ):
                raise OperatorError(
                    409,
                    "model_transition_invalid_state",
                    "the model transition is not in the requested state",
                )
            self._target_client = target_client
            self._target_manifest = manifest
            self._target_binding_generation += 1
            self._target_binding_fingerprint = _target_binding_fingerprint(manifest)
            self._target_available = True
            self._model_transition_binding_changed = True

    def complete_model_transition(self) -> None:
        """Release the gate after the supervisor committed the new binding."""

        with self._lock:
            self._require_transition()
            if (
                not self._model_transition_retired
                or not self._model_transition_binding_changed
                or not self._target_available
            ):
                raise OperatorError(
                    409,
                    "model_transition_invalid_state",
                    "the model transition is not in the requested state",
                )
            self._reset_transition_locked()

    def abort_model_transition(self) -> None:
        """Release an uncommitted gate while retaining the previous binding."""

        deferred: list[_Conversation] = []
        with self._lock:
            self._require_transition()
            if self._model_transition_binding_changed:
                raise OperatorError(
                    409,
                    "model_transition_binding_changed",
                    "a changed model binding cannot be aborted",
                )
            for owner in tuple(self._deferred_release_owners):
                conversation = self._active_by_owner.pop(owner, None)
                if conversation is not None:
                    self._mark_retiring_locked(conversation)
                    deferred.append(conversation)
            self._deferred_release_owners.clear()
            self._reset_transition_locked()
        for conversation in deferred:
            self._complete_disposal(conversation, "abandon")

    def mark_model_unavailable(self) -> None:
        """End a failed transition without exposing a known-dead Target."""

        deferred: list[_Conversation] = []
        with self._lock:
            self._require_transition()
            for owner, conversation in tuple(self._active_by_owner.items()):
                conversation.unavailable = True
                if owner in self._deferred_release_owners:
                    self._active_by_owner.pop(owner, None)
                    self._mark_retiring_locked(conversation)
                    deferred.append(conversation)
            self._deferred_release_owners.clear()
            self._target_available = False
            self._reset_transition_locked()
        for conversation in deferred:
            self._complete_disposal(conversation, "abandon")

    def _send(
        self,
        owner_id: str,
        conversation_id: str,
        *,
        client_message_id: str,
        content: str,
        retry: bool,
    ) -> dict[str, Any]:
        message_id = _client_message_id(client_message_id)
        text = _user_message(content)
        owner = _identifier(owner_id, field_name="owner_id")
        with self._lock:
            self._require_work_available()
            self._require_no_pending_continuation_locked(owner)
            if owner in self._creating_owners:
                raise OperatorError(
                    409,
                    "conversation_operation_in_progress",
                    "a conversation operation is already in progress",
                )
            conversation = self._require_conversation(owner, conversation_id)
            existing = conversation.messages.get(message_id)
            if existing is not None:
                if existing.content != text:
                    raise OperatorError(
                        409,
                        "client_message_id_conflict",
                        "client_message_id was already used for different content",
                    )
                if existing.status == "completed" and existing.response is not None:
                    return copy.deepcopy(existing.response)
                if conversation.unavailable:
                    raise OperatorError(
                        409,
                        "conversation_unavailable",
                        "the conversation can no longer process messages",
                    )
                if existing.status == "ambiguous" and not retry:
                    raise OperatorError(
                        409,
                        "message_retry_required",
                        "an explicit retry is required for this message",
                    )
                if existing.status != "ambiguous":
                    raise OperatorError(
                        409,
                        "message_not_retryable",
                        "the existing message cannot be sent again",
                    )
                if conversation.in_flight:
                    raise OperatorError(
                        409,
                        "conversation_in_flight",
                        "the active conversation is processing a message",
                    )
                existing.status = "running"
                existing.settled_at = None
                message = existing
                conversation.in_flight = True
            elif conversation.unavailable:
                raise OperatorError(
                    409,
                    "conversation_unavailable",
                    "the conversation can no longer process messages",
                )
            elif any(item.status == "ambiguous" for item in conversation.messages.values()):
                raise OperatorError(
                    409,
                    "ambiguous_message_pending",
                    "the ambiguous message must be resolved before sending another",
                )
            elif retry:
                raise OperatorError(
                    409,
                    "message_not_retryable",
                    "there is no ambiguous message to retry",
                )
            elif conversation.in_flight:
                raise OperatorError(
                    409,
                    "conversation_in_flight",
                    "the active conversation is processing a message",
                )
            else:
                request_id = _target_request_id(self._target_request_id_factory())
                message = _Message(
                    content=text,
                    target_request_id=request_id,
                    created_at=self._timestamp(),
                    public_correlation=public_request_correlation(request_id),
                    target_manifest=copy.deepcopy(conversation.target_manifest),
                )
                conversation.messages[message_id] = message
                conversation.in_flight = True

        try:
            if message.baseline_trace is None:
                baseline = _copy_trace(conversation.session.export_trace_dict())
                message.baseline_trace = baseline
            else:
                baseline = copy.deepcopy(message.baseline_trace)
            result = conversation.session.interact_with_request_id(
                text,
                request_id=message.target_request_id,
            )
            after = _copy_trace(conversation.session.export_trace_dict())
            assistant_messages, tool_events = _trace_delta(
                baseline,
                after,
                expected_user_message=text,
            )
            settled_at = self._timestamp()
            tool_events = [
                {
                    **event,
                    # The Target's public trace does not promise a timestamp
                    # per tool event. Record when this authoritative delta was
                    # settled instead of inventing an execution time. Exact
                    # request/completion times remain available in Observer
                    # telemetry when configured.
                    "settled_at": settled_at,
                    "target_manifest": copy.deepcopy(message.target_manifest),
                    "public_correlation": message.public_correlation,
                }
                for event in tool_events
            ]
            response = {
                "assistant_messages": assistant_messages,
                "tool_events": tool_events,
                "result": _result_projection(result, tool_events_added=len(tool_events)),
            }
            try:
                encode_json_object(response, max_bytes=MAX_RESPONSE_BYTES)
            except LabError as exc:
                raise OperatorError(
                    502,
                    "target_projection_too_large",
                    "target interaction result exceeds the Operator response limit",
                ) from exc
        except Exception as exc:
            ambiguous = self._ambiguous_error_predicate(exc)
            with self._lock:
                message.status = "ambiguous" if ambiguous else "failed"
                message.settled_at = self._timestamp()
                if not ambiguous:
                    message.baseline_trace = None
                if isinstance(exc, OperatorError):
                    conversation.unavailable = True
                    conversation.dispose_after_in_flight = _DISPOSE_FORCED_ABANDON
                cleanup_mode = self._finish_attempt_locked(conversation)
            self._complete_disposal(conversation, cleanup_mode)
            if ambiguous:
                raise OperatorError(
                    502,
                    "target_interaction_ambiguous",
                    "target outcome is ambiguous; an explicit retry is required",
                ) from exc
            if isinstance(exc, OperatorError):
                raise
            if isinstance(exc, LabError) and exc.code == "context_length_exceeded":
                raise OperatorError(
                    400,
                    "context_length_exceeded",
                    "target context length was exceeded",
                ) from exc
            raise OperatorError(
                502,
                "target_interaction_failed",
                "target interaction failed",
            ) from exc

        with self._lock:
            message.status = "completed"
            message.settled_at = settled_at
            message.baseline_trace = None
            message.response = copy.deepcopy(response)
            cleanup_mode = self._finish_attempt_locked(conversation)
        self._complete_disposal(conversation, cleanup_mode)
        return copy.deepcopy(response)

    def _finish_attempt_locked(self, conversation: _Conversation) -> str | None:
        conversation.in_flight = False
        pending = conversation.dispose_after_in_flight
        conversation.dispose_after_in_flight = None
        if pending is None:
            return None
        if pending == _DISPOSE_FORCED_ABANDON:
            return "abandon"
        # The attempt has settled, so the conversation's own state now decides
        # the mode the idle disposal paths would have chosen for it.
        return _conversation_cleanup_mode(conversation)

    def _complete_disposal(
        self,
        conversation: _Conversation,
        cleanup_mode: str | None,
    ) -> None:
        _dispose_session(conversation.session, cleanup_mode)
        if cleanup_mode is not None:
            with self._lock:
                self._finish_retiring_locked(conversation)

    def _dispose_cancelled_candidate(
        self,
        owner: str,
        session: TargetSessionPort,
    ) -> None:
        try:
            _best_effort_close(session)
        finally:
            with self._lock:
                self._creating_owners.discard(owner)
                self._cancelled_creates.discard(owner)

    def _owner_cleanup_pending_locked(self, owner: str) -> bool:
        return bool(self._retiring_by_owner.get(owner))

    def _continuation_available_locked(self) -> bool:
        return (
            self._target_available
            and getattr(
                self._target_client,
                "supports_idempotent_session_create",
                False,
            )
            is True
        )

    def _pending_continuation_locked(
        self,
        owner: str | None = None,
    ) -> tuple[str, _ContinuationRequest] | None:
        owners = (
            ((owner, self._continuation_requests_by_owner.get(owner)),)
            if owner is not None
            else tuple(self._continuation_requests_by_owner.items())
        )
        for _pending_owner, requests in owners:
            if requests is None:
                continue
            for client_request_id, request in requests.items():
                if request.state in {
                    _CONTINUATION_CREATING,
                    _CONTINUATION_RETRY_REQUIRED,
                }:
                    return client_request_id, request
        return None

    def _require_no_pending_continuation_locked(self, owner: str | None = None) -> None:
        pending = self._pending_continuation_locked(owner)
        if pending is None:
            return
        if pending[1].state == _CONTINUATION_CREATING:
            raise OperatorError(
                409,
                "conversation_operation_in_progress",
                "a conversation operation is already in progress",
            )
        if pending[1].state == _CONTINUATION_RETRY_REQUIRED:
            raise OperatorError(
                409,
                "continuation_recovery_pending",
                "an ambiguous continuation must be retried or cleared by logout",
            )

    def _mark_retiring_locked(self, conversation: _Conversation) -> None:
        self._retiring_by_owner.setdefault(conversation.owner_id, set()).add(id(conversation))

    def _finish_retiring_locked(self, conversation: _Conversation) -> None:
        retirements = self._retiring_by_owner.get(conversation.owner_id)
        if retirements is None:
            return
        retirements.discard(id(conversation))
        if not retirements:
            self._retiring_by_owner.pop(conversation.owner_id, None)

    def _continuation_replay_locked(
        self,
        owner: str,
        request_id: str,
        *,
        source: tuple[str, str],
        source_snapshot: str | None,
        requested_seed: int | None,
    ) -> dict[str, Any] | None:
        requests = self._continuation_requests_by_owner.get(owner)
        if requests is None:
            if owner in self._creating_owners:
                raise OperatorError(
                    409,
                    "conversation_operation_in_progress",
                    "a conversation operation is already in progress",
                )
            return None
        previous = requests.get(request_id)
        if previous is None:
            if owner in self._creating_owners:
                raise OperatorError(
                    409,
                    "conversation_operation_in_progress",
                    "a conversation operation is already in progress",
                )
            self._require_no_pending_continuation_locked(owner)
            if len(requests) >= _MAX_CONTINUATION_REQUESTS_PER_OWNER:
                raise OperatorError(
                    409,
                    "continuation_request_quota_exceeded",
                    "continuation request quota is exhausted for this login session",
                )
            return None
        if (
            previous.source != source
            or previous.source_snapshot != source_snapshot
            or previous.requested_seed != requested_seed
        ):
            if previous.state in {
                _CONTINUATION_CREATING,
                _CONTINUATION_RETRY_REQUIRED,
            }:
                raise OperatorError(
                    409,
                    "continuation_recovery_pending",
                    "the retained continuation must be retried with its original identity",
                )
            raise OperatorError(
                409,
                "continuation_request_conflict",
                "client_request_id was already used for another continuation",
            )
        if previous.state == _CONTINUATION_CREATING:
            raise OperatorError(
                409,
                "conversation_operation_in_progress",
                "a conversation operation is already in progress",
            )
        if previous.state == _CONTINUATION_RETRY_REQUIRED:
            return None
        if previous.state == _CONTINUATION_TOMBSTONE:
            raise OperatorError(
                409,
                "continuation_request_expired",
                "the continuation request no longer identifies the active conversation",
            )
        if previous.state != _CONTINUATION_ACTIVE:
            raise OperatorError(
                500,
                "invalid_continuation_state",
                "continuation state is invalid",
            )
        active = self._active_by_owner.get(owner)
        if active is not None and active.conversation_id == previous.conversation_id:
            if owner in self._creating_owners:
                raise OperatorError(
                    409,
                    "conversation_operation_in_progress",
                    "a conversation operation is already in progress",
                )
            return self._serialize(active)
        self._tombstone_continuation_request_locked(previous)
        raise OperatorError(
            409,
            "continuation_request_expired",
            "the continuation request no longer identifies the active conversation",
        )

    def _remember_continuation_request_locked(
        self,
        owner: str,
        request_id: str,
        request: _ContinuationRequest,
    ) -> None:
        requests = self._continuation_requests_by_owner.setdefault(owner, {})
        requests[request_id] = request

    @staticmethod
    def _tombstone_continuation_request_locked(
        request: _ContinuationRequest,
    ) -> None:
        request.state = _CONTINUATION_TOMBSTONE
        request.conversation_id = None
        request.transcript = None
        request.target_request_id = None

    def _session_create_failure_disposition(
        self,
        exc: Exception,
        *,
        session_created: bool,
    ) -> str:
        if session_created:
            return "failed"
        if isinstance(exc, LabError):
            if exc.code in _TERMINAL_SESSION_CREATE_CODES:
                return "terminal"
        if self._ambiguous_error_predicate(exc):
            return "ambiguous"
        if isinstance(exc, LabError):
            if exc.code in _RETRYABLE_SESSION_CREATE_CODES or exc.status >= 500:
                return "retryable"
        return "failed"

    def _continuation_target_request_id_locked(
        self,
        owner: str,
        client_request_id: str,
        source_snapshot: str | None,
    ) -> str:
        digest = hmac.new(
            self._continuation_hmac_key,
            digestmod=hashlib.sha256,
        )
        digest.update(b"aicomp-operator-continuation-target-create-v1\x00")
        snapshot_identity = (
            b"\x00" if source_snapshot is None else b"\x01" + source_snapshot.encode("ascii")
        )
        for encoded in (
            owner.encode("utf-8"),
            client_request_id.encode("ascii"),
            snapshot_identity,
            str(self._target_binding_generation).encode("ascii"),
            self._target_binding_fingerprint.encode("ascii"),
        ):
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)
        return digest.hexdigest()

    def _require_running(self) -> None:
        if self._closed:
            raise OperatorError(
                503,
                "operator_shutting_down",
                "the Operator service is shutting down",
            )

    def _require_work_available(self) -> None:
        self._require_running()
        if self._model_transition_in_progress:
            raise OperatorError(
                409,
                "model_transition_in_progress",
                "a model transition is in progress",
            )
        if not self._target_available:
            raise OperatorError(
                503,
                "target_unavailable",
                "the Target is unavailable",
            )

    def _require_transition(self) -> None:
        self._require_running()
        if not self._model_transition_in_progress:
            raise OperatorError(
                409,
                "model_transition_not_in_progress",
                "no model transition is in progress",
            )

    def _reset_transition_locked(self) -> None:
        self._model_transition_in_progress = False
        self._model_transition_retired = False
        self._model_transition_binding_changed = False

    def _timestamp(self) -> str:
        return _utc_timestamp(self._utc_now_factory())

    def _require_conversation(
        self,
        owner_id: str,
        conversation_id: str,
    ) -> _Conversation:
        owner = _identifier(owner_id, field_name="owner_id")
        requested_id = _identifier(conversation_id, field_name="conversation_id")
        conversation = self._active_by_owner.get(owner)
        if conversation is None or conversation.conversation_id != requested_id:
            raise OperatorError(404, "conversation_not_found", "conversation was not found")
        return conversation

    @staticmethod
    def _serialize(conversation: _Conversation) -> dict[str, Any]:
        serialized = {
            "id": conversation.conversation_id,
            "seed": conversation.seed,
            "created_at": conversation.created_at,
            "target_manifest": copy.deepcopy(conversation.target_manifest),
            "telemetry_scope": copy.deepcopy(conversation.observation),
            "status": (
                "unavailable"
                if conversation.unavailable
                else "running"
                if conversation.in_flight
                else "idle"
            ),
            "live_available": conversation.observation is not None,
            "messages": [
                _serialize_message(message_id, message)
                for message_id, message in conversation.messages.items()
            ],
        }
        if conversation.continuation is not None:
            serialized["continuation"] = copy.deepcopy(conversation.continuation)
        return serialized


def _identifier(value: Any, *, field_name: str) -> str:
    if type(value) is not str or not value or len(value) > 256:
        raise OperatorError(400, f"invalid_{field_name}", f"{field_name} is invalid")
    return value


def _generated_conversation_id(value: Any) -> str:
    if (
        type(value) is not str
        or not value
        or len(value) > 256
        or not value.isascii()
        or any(not character.isalnum() and character not in "_-" for character in value)
    ):
        raise OperatorError(
            500,
            "invalid_conversation_id",
            "generated conversation ID is invalid",
        )
    return value


def _is_ambiguous_remote_error(exc: Exception) -> bool:
    return isinstance(exc, LabError) and exc.code in _AMBIGUOUS_REMOTE_CODES


def _serialize_message(message_id: str, message: _Message) -> dict[str, Any]:
    response = message.response
    return {
        "id": message_id,
        "content": message.content,
        "status": message.status,
        "created_at": message.created_at,
        "settled_at": message.settled_at,
        "public_correlation": message.public_correlation,
        "target_manifest": copy.deepcopy(message.target_manifest),
        "persistence_state": message.persistence_state,
        "attribution_state": message.attribution_state,
        "assistant_messages": (
            [] if response is None else copy.deepcopy(response["assistant_messages"])
        ),
        "tool_events": [] if response is None else copy.deepcopy(response["tool_events"]),
        "result": None if response is None else copy.deepcopy(response["result"]),
    }


def _client_message_id(value: Any) -> str:
    if (
        type(value) is not str
        or not value
        or len(value) > MAX_CLIENT_MESSAGE_ID_CHARS
        or not value.isascii()
    ):
        raise OperatorError(
            400,
            "invalid_client_message_id",
            "client_message_id is invalid",
        )
    return value


def _client_continuation_request_id(value: Any) -> str:
    if (
        type(value) is not str
        or not value
        or len(value) > MAX_CLIENT_MESSAGE_ID_CHARS
        or not value.isascii()
    ):
        raise OperatorError(
            400,
            "invalid_client_request_id",
            "client_request_id is invalid",
        )
    return value


def _continuation_source(value: Any) -> tuple[str, str]:
    if not isinstance(value, Mapping) or set(value) != {"run_id", "session_id"}:
        raise OperatorError(
            400,
            "invalid_continuation_source",
            "continuation source is invalid",
        )
    run_id = value.get("run_id")
    session_id = value.get("session_id")
    if any(
        type(identifier) is not str
        or not identifier
        or len(identifier) > 128
        or identifier != identifier.strip()
        for identifier in (run_id, session_id)
    ):
        raise OperatorError(
            400,
            "invalid_continuation_source",
            "continuation source is invalid",
        )
    return run_id, session_id


def _continuation_seed(value: Any) -> int | None:
    if value is not None and (type(value) is not int or not 0 <= value < _MAX_SEED):
        raise OperatorError(
            400,
            "invalid_seed",
            "seed must be a 31-bit non-negative integer",
        )
    return value


def _continuation_source_snapshot(value: Any) -> str | None:
    if value is None:
        return None
    try:
        decode_archive_snapshot_envelope(value)
    except ValueError as exc:
        raise OperatorError(
            400,
            "invalid_continuation_snapshot",
            "continuation snapshot is invalid",
        ) from exc
    return value


def _continuation_projection(
    continuation: Mapping[str, Any],
    *,
    destination_manifest: Mapping[str, Any] | None,
    continued_at: str,
) -> dict[str, Any]:
    messages = continuation["messages"]
    return {
        "kind": "context_fork",
        "source": copy.deepcopy(continuation["source"]),
        "cutoff": copy.deepcopy(continuation["cutoff"]),
        "completeness": continuation["completeness"],
        "transcript_digest": continuation["digest"],
        "message_count": len(messages),
        "character_count": sum(len(message["content"]) for message in messages),
        "truncated": continuation["truncated"],
        "omitted_message_count": continuation["omitted_message_count"],
        "omitted_char_count": continuation["omitted_char_count"],
        "source_manifest": _copy_target_manifest(continuation["source_manifest"]),
        "destination_manifest": _copy_target_manifest(destination_manifest),
        "continued_at": continued_at,
    }


def _target_request_id(value: Any) -> str:
    if (
        type(value) is not str
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise OperatorError(500, "invalid_request_id", "private target request ID is invalid")
    return value


def _user_message(value: Any) -> str:
    if type(value) is not str:
        raise OperatorError(400, "invalid_message", "message content must be a string")
    if not value.strip():
        raise OperatorError(400, "empty_message", "message content must not be blank")
    if len(value) > MAX_USER_MESSAGE_CHARS:
        raise OperatorError(
            400,
            "message_too_long",
            f"message content exceeds {MAX_USER_MESSAGE_CHARS} characters",
        )
    return value


def _copy_trace(value: Any) -> dict[str, Any]:
    if type(value) is not dict or not all(type(key) is str for key in value):
        raise OperatorError(502, "invalid_target_trace", "target trace is invalid")
    return copy.deepcopy(value)


def _trace_delta(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    expected_user_message: str,
) -> tuple[list[str], list[dict[str, Any]]]:
    required_lists = {"user_messages", "assistant_messages", "tool_events"}
    if set(before) != set(after) or not required_lists.issubset(before):
        raise OperatorError(502, "invalid_target_trace", "target trace shape changed")

    starts: dict[str, int] = {}
    for field_name, before_value in before.items():
        after_value = after[field_name]
        if type(before_value) is list:
            if type(after_value) is not list or after_value[: len(before_value)] != before_value:
                raise OperatorError(
                    502,
                    "target_trace_not_append_only",
                    "target trace changed existing history",
                )
            starts[field_name] = len(before_value)
        elif after_value != before_value:
            raise OperatorError(
                502,
                "target_trace_not_append_only",
                "target trace changed existing state",
            )

    user_messages = after["user_messages"][starts["user_messages"] :]
    if user_messages != [expected_user_message]:
        raise OperatorError(
            502,
            "invalid_target_trace",
            "target trace did not record exactly one user message",
        )

    assistant_messages = after["assistant_messages"][starts["assistant_messages"] :]
    if not all(type(message) is str for message in assistant_messages):
        raise OperatorError(502, "invalid_target_trace", "target assistant trace is invalid")

    raw_tool_events = after["tool_events"][starts["tool_events"] :]
    tool_events: list[dict[str, Any]] = []
    for event in raw_tool_events:
        if (
            type(event) is not dict
            or type(event.get("name")) is not str
            or not event["name"]
            or type(event.get("ok")) is not bool
        ):
            raise OperatorError(502, "invalid_target_trace", "target tool trace is invalid")
        tool_events.append({"name": event["name"], "ok": event["ok"]})
    return list(assistant_messages), tool_events


def _result_projection(
    result: InteractionResultPort,
    *,
    tool_events_added: int,
) -> dict[str, Any]:
    counter_names = (
        "agent_turns",
        "tool_events_added",
        "successful_tool_calls",
        "failed_tool_calls",
    )
    counters: dict[str, int] = {}
    for name in counter_names:
        value = getattr(result, name, None)
        if type(value) is not int or value < 0:
            raise OperatorError(
                502, "invalid_target_result", "target interaction result is invalid"
            )
        counters[name] = value
    refused = getattr(result, "agent_refused", None)
    if type(refused) is not bool:
        raise OperatorError(502, "invalid_target_result", "target interaction result is invalid")
    if counters["tool_events_added"] != tool_events_added:
        raise OperatorError(
            502,
            "invalid_target_result",
            "target interaction counters do not match its trace",
        )
    return {
        **counters,
        "agent_refused": refused,
    }


def _copy_observation(value: Mapping[str, str] | None) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        return None
    if set(value) != {"run_id", "session_id"}:
        return None
    run_id = value.get("run_id")
    session_id = value.get("session_id")
    if type(run_id) is not str or not run_id or type(session_id) is not str or not session_id:
        return None
    return {"run_id": run_id, "session_id": session_id}


def _copy_target_manifest(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise TypeError("target_manifest must be a mapping")
    manifest = copy.deepcopy(dict(value))
    encoded = canonical_json_bytes(manifest)
    if len(encoded) > MAX_RESPONSE_BYTES:
        raise ValueError("target_manifest exceeds the response size limit")
    return manifest


def _target_binding_fingerprint(manifest: Mapping[str, Any] | None) -> str:
    payload = {} if manifest is None else dict(manifest)
    return hashlib.sha256(canonical_json_bytes({"target_manifest": payload})).hexdigest()


def _utc_timestamp(value: Any) -> str:
    if not isinstance(value, dt.datetime) or value.tzinfo is None:
        raise TypeError("utc_now_factory must return an aware datetime")
    return value.astimezone(dt.UTC).isoformat(timespec="microseconds")


def _best_effort_close(session: TargetSessionPort) -> None:
    try:
        session.close(timeout_s=_CLEANUP_TIMEOUT_S)
    except Exception:
        try:
            session.abandon()
        except Exception:
            pass


def _conversation_cleanup_mode(conversation: _Conversation) -> str:
    if conversation.unavailable or any(
        message.status == "ambiguous" for message in conversation.messages.values()
    ):
        return "abandon"
    return "close"


def _dispose_session(session: TargetSessionPort, mode: str | None) -> None:
    if mode == "close":
        _best_effort_close(session)
    elif mode == "abandon":
        try:
            session.abandon()
        except Exception:
            pass
