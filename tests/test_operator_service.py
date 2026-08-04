"""Unit tests for the boundary-preserving Operator conversation service."""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import hmac
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest

import lab.operator.service as operator_service_module
from lab.client.target import RemoteTargetError
from lab.operator.service import OperatorError, OperatorService
from lab.shared.correlation import public_request_correlation
from lab.shared.protocol import MAX_RESPONSE_BYTES, canonical_json_bytes

TARGET_MANIFEST = {
    "model_id": "deterministic-test",
    "backend_alias": "deterministic_rules",
    "framework": "lab.rules",
}
CORRELATION_A = public_request_correlation("a" * 64)
SNAPSHOT_TOKEN = "v1.Y2xhaW1z." + "s" * 43


@dataclass(frozen=True)
class FakeInteractionResult:
    seed: int
    total_tool_events: int = 0
    tool_events_added: int = 0
    agent_turns: int = 0
    successful_tool_calls: int = 0
    failed_tool_calls: int = 0
    agent_refused: bool = False


class FakeSession:
    def __init__(
        self,
        seed: int,
        *,
        observation: dict[str, str] | None = None,
    ) -> None:
        self.seed = seed
        self.observation = copy.deepcopy(observation)
        self.raw_session_id = "raw-target-session-secret"
        self.trace: dict[str, Any] = {
            "seed": seed,
            "user_messages": [],
            "assistant_messages": [],
            "tool_events": [],
            "egress": [],
        }
        self.close_calls = 0
        self.abandon_calls = 0
        self.close_entered: threading.Event | None = None
        self.close_release: threading.Event | None = None
        self.requests: list[tuple[str, str]] = []
        self.next_assistant_messages = ["default reply"]
        self.next_tool_events: list[dict[str, Any]] = []
        self.next_result: FakeInteractionResult | None = None
        self.ambiguous_after_apply_once = False
        self._ambiguous_raised = False
        self.entered: threading.Event | None = None
        self.release: threading.Event | None = None
        self.rewrite_history = False
        self.close_error: Exception | None = None
        self.next_error: Exception | None = None

    def interact_with_request_id(
        self,
        content: str,
        *,
        request_id: str,
    ) -> FakeInteractionResult:
        self.requests.append((content, request_id))
        if self.entered is not None:
            self.entered.set()
            assert self.release is not None
            if not self.release.wait(timeout=5):
                raise RuntimeError("test did not release the blocking interaction")
        if self.next_error is not None:
            error = self.next_error
            self.next_error = None
            raise error
        replay = self.ambiguous_after_apply_once and self._ambiguous_raised
        if not replay:
            self.trace["user_messages"].append(content)
            self.trace["assistant_messages"].extend(self.next_assistant_messages)
            self.trace["tool_events"].extend(copy.deepcopy(self.next_tool_events))
        if self.rewrite_history:
            self.trace["assistant_messages"][0] = "rewritten history"
        if self.ambiguous_after_apply_once and not self._ambiguous_raised:
            self._ambiguous_raised = True
            raise RemoteTargetError(
                502,
                "remote_transport_error",
                "synthetic ambiguous response loss",
            )
        if self.next_result is not None:
            return self.next_result
        successful = sum(event["ok"] is True for event in self.next_tool_events)
        failed = sum(event["ok"] is False for event in self.next_tool_events)
        return FakeInteractionResult(
            seed=self.seed,
            tool_events_added=len(self.next_tool_events),
            agent_turns=1,
            successful_tool_calls=successful,
            failed_tool_calls=failed,
        )

    def export_trace_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self.trace)

    def close(self, *, timeout_s: float | None = None) -> None:
        assert timeout_s == 1.0
        self.close_calls += 1
        if self.close_entered is not None:
            self.close_entered.set()
            assert self.close_release is not None
            if not self.close_release.wait(timeout=5):
                raise RuntimeError("test did not release the blocking close")
        if self.close_error is not None:
            raise self.close_error

    def abandon(self) -> None:
        self.abandon_calls += 1


class FakeTargetClient:
    def __init__(self) -> None:
        self.supports_idempotent_session_create = True
        self.sessions: list[FakeSession] = []
        self.continuations: list[dict[str, Any] | None] = []
        self.session_create_requests: list[str | None] = []
        self.create_error: Exception | None = None
        self.ambiguous_create_after_commit_once = False
        self._ambiguous_create_raised = False
        self._sessions_by_create_request: dict[str, FakeSession] = {}
        self.cached_create_error: Exception | None = None
        self.observation: dict[str, str] | None = {
            "run_id": "run-visible-only-inside",
            "session_id": "obs-secret",
        }
        self.manifest: dict[str, Any] = copy.deepcopy(TARGET_MANIFEST)
        self.create_entered: threading.Event | None = None
        self.create_release: threading.Event | None = None
        self.next_close_entered: threading.Event | None = None
        self.next_close_release: threading.Event | None = None
        self.next_close_error: Exception | None = None

    def create_session(
        self,
        seed: int,
        *,
        continuation: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> FakeSession:
        if self.create_entered is not None:
            self.create_entered.set()
            assert self.create_release is not None
            if not self.create_release.wait(timeout=5):
                raise RuntimeError("test did not release the blocking create")
        self.session_create_requests.append(request_id)
        if self.create_error is not None:
            raise self.create_error
        if request_id is not None and request_id in self._sessions_by_create_request:
            if self.cached_create_error is not None:
                raise self.cached_create_error
            return self._sessions_by_create_request[request_id]
        session = FakeSession(
            seed,
            observation=self.observation,
        )
        session.close_entered = self.next_close_entered
        session.close_release = self.next_close_release
        session.close_error = self.next_close_error
        self.next_close_entered = None
        self.next_close_release = None
        self.next_close_error = None
        self.sessions.append(session)
        self.continuations.append(copy.deepcopy(continuation))
        if request_id is not None:
            self._sessions_by_create_request[request_id] = session
        if (
            self.ambiguous_create_after_commit_once
            and not self._ambiguous_create_raised
            and request_id is not None
        ):
            self._ambiguous_create_raised = True
            raise RemoteTargetError(
                502,
                "remote_transport_error",
                "synthetic session-create response loss",
            )
        return session


def make_service(
    client: FakeTargetClient,
    *,
    seed_factory: Callable[[], int] | None = None,
    conversation_id_factory: Callable[[], str] | None = None,
) -> OperatorService:
    conversation_ids = iter(("conversation-one", "conversation-two", "conversation-three"))
    target_request_ids = iter(("a" * 64, "b" * 64, "c" * 64))
    ticks = iter(
        dt.datetime(2026, 7, 30, 0, 0, tzinfo=dt.UTC) + dt.timedelta(seconds=offset)
        for offset in range(100)
    )
    return OperatorService(
        client,
        conversation_id_factory=(
            (lambda: next(conversation_ids))
            if conversation_id_factory is None
            else conversation_id_factory
        ),
        target_request_id_factory=lambda: next(target_request_ids),
        seed_factory=(lambda: 777) if seed_factory is None else seed_factory,
        continuation_hmac_key=b"k" * 32,
        utc_now_factory=lambda: next(ticks),
    )


def continuation_transcript(
    *,
    session_id: str = "session-archive",
    assistant: str = "archived answer",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": 1,
        "source": {
            "run_id": "run-archive",
            "session_id": session_id,
        },
        "cutoff": {
            "snapshot_max_event_id": 50,
            "first_event_id": 10,
            "last_event_id": 20,
            "first_sequence": 2,
            "last_sequence": 12,
        },
        "completeness": "best_effort",
        "messages": [
            {"role": "user", "content": "archived question"},
            {"role": "assistant", "content": assistant},
        ],
        "truncated": False,
        "omitted_message_count": 0,
        "omitted_char_count": 0,
        "source_manifest": copy.deepcopy(TARGET_MANIFEST),
    }
    payload["digest"] = "sha256:" + hashlib.sha256(canonical_json_bytes(payload)).hexdigest()
    return payload


def test_create_and_current_expose_only_browser_safe_conversation_state() -> None:
    client = FakeTargetClient()
    service = make_service(client)

    created = service.create_conversation("owner-a")

    assert created == {
        "id": "conversation-one",
        "seed": 777,
        "created_at": "2026-07-30T00:00:00.000000+00:00",
        "target_manifest": TARGET_MANIFEST,
        "telemetry_scope": {
            "run_id": "run-visible-only-inside",
            "session_id": "obs-secret",
        },
        "status": "idle",
        "live_available": True,
        "messages": [],
    }
    assert service.current_conversation("owner-a") == created
    assert service.observation("owner-a", created["id"]) == {
        "run_id": "run-visible-only-inside",
        "session_id": "obs-secret",
    }
    rendered = repr(created)
    assert "raw-target-session-secret" not in rendered


def test_missing_or_invalid_observation_only_disables_live_updates() -> None:
    for observation in (
        None,
        {"run_id": "run-only"},
        {"run_id": "", "session_id": "session"},
    ):
        client = FakeTargetClient()
        client.observation = observation
        service = make_service(client)

        created = service.create_conversation("owner-a")

        assert created["live_available"] is False
        assert created["telemetry_scope"] is None
        assert service.observation("owner-a", created["id"]) is None


def test_continuation_stages_a_new_session_and_exposes_lineage_without_transcript() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    previous = service.create_conversation("owner-a", seed=11)
    previous_session = client.sessions[0]
    continuation = continuation_transcript()
    client.observation = {
        "run_id": "run-child",
        "session_id": "session-child",
    }

    created = service.continue_conversation(
        "owner-a",
        seed=22,
        client_request_id="continue-request-one",
        continuation=continuation,
    )

    assert created["id"] == "conversation-two"
    assert created["seed"] == 22
    assert created["telemetry_scope"] == {
        "run_id": "run-child",
        "session_id": "session-child",
    }
    assert created["continuation"] == {
        "kind": "context_fork",
        "source": continuation["source"],
        "cutoff": continuation["cutoff"],
        "completeness": "best_effort",
        "transcript_digest": continuation["digest"],
        "message_count": 2,
        "character_count": len("archived questionarchived answer"),
        "truncated": False,
        "omitted_message_count": 0,
        "omitted_char_count": 0,
        "source_manifest": TARGET_MANIFEST,
        "destination_manifest": TARGET_MANIFEST,
        "continued_at": "2026-07-30T00:00:01.000000+00:00",
    }
    assert client.continuations == [None, continuation]
    assert previous_session.close_calls == 1
    assert service.current_conversation("owner-a") == created
    serialized = repr(created)
    assert "archived question" not in serialized
    assert "archived answer" not in serialized
    assert previous["telemetry_scope"] != created["telemetry_scope"]


def test_continuation_candidate_failure_keeps_the_previous_conversation_active() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    previous = service.create_conversation("owner-a")
    previous_session = client.sessions[0]
    client.create_error = RuntimeError("private candidate failure")

    with pytest.raises(OperatorError) as failure:
        service.continue_conversation(
            "owner-a",
            client_request_id="continue-request-one",
            continuation=continuation_transcript(),
        )

    assert_error(failure, status=502, code="target_session_create_failed")
    assert service.current_conversation("owner-a") == previous
    assert previous_session.close_calls == 0
    assert previous_session.abandon_calls == 0


def test_ambiguous_continuation_create_retains_exact_private_retry_state() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    previous = service.create_conversation("owner-a", seed=11)
    original = continuation_transcript()
    client.ambiguous_create_after_commit_once = True

    with pytest.raises(OperatorError) as ambiguous:
        service.continue_conversation(
            "owner-a",
            seed=None,
            client_request_id="continue-request-one",
            continuation=original,
        )

    assert_error(ambiguous, status=502, code="target_session_create_ambiguous")
    assert service.current_conversation("owner-a") == previous
    recovery = service.continuation_recovery("owner-a")
    assert recovery == {
        "status": "retry_required",
        "client_request_id": "continue-request-one",
        "source": original["source"],
        "requested_seed": None,
    }
    private_request_id = client.session_create_requests[-1]
    assert type(private_request_id) is str
    assert len(private_request_id) == 64
    assert private_request_id not in repr(ambiguous.value)
    assert private_request_id not in repr(recovery)

    # Reading/navigation and a changed archive snapshot must not mutate the
    # retained first attempt.
    assert service.current_conversation("owner-a") == previous
    changed_archive = continuation_transcript(assistant="newly appended answer")
    retried = service.continue_conversation(
        "owner-a",
        client_request_id="continue-request-one",
        continuation=changed_archive,
    )

    assert retried["seed"] == 777
    assert client.session_create_requests[-2:] == [private_request_id, private_request_id]
    assert client.continuations[-1] == original
    assert len(client.sessions) == 2
    assert service.continuation_recovery("owner-a") is None


def test_pending_continuation_gates_other_work_and_logout_is_the_only_local_clear() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    previous = service.create_conversation("owner-a")
    client.ambiguous_create_after_commit_once = True
    source = continuation_transcript()
    with pytest.raises(OperatorError):
        service.continue_conversation(
            "owner-a",
            client_request_id="continue-request-one",
            continuation=source,
        )

    blocked_calls = (
        lambda: service.create_conversation("owner-a"),
        lambda: service.send_message(
            "owner-a",
            previous["id"],
            client_message_id="blocked-message",
            content="blocked",
        ),
        lambda: service.continue_conversation(
            "owner-a",
            client_request_id="continue-request-two",
            continuation=continuation_transcript(session_id="another-session"),
        ),
        service.prepare_model_transition,
    )
    for call in blocked_calls:
        with pytest.raises(OperatorError) as blocked:
            call()
        assert_error(blocked, status=409, code="continuation_recovery_pending")

    with pytest.raises(OperatorError) as changed_source:
        service.continue_conversation(
            "owner-a",
            client_request_id="continue-request-one",
            continuation=continuation_transcript(session_id="another-session"),
        )
    assert_error(changed_source, status=409, code="continuation_recovery_pending")
    assert service.continuation_recovery("owner-a") is not None

    service.logout("owner-a")
    assert service.continuation_recovery("owner-a") is None
    service.prepare_model_transition()
    service.abort_model_transition()


def test_failed_continuation_id_is_retained_as_a_counted_tombstone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        operator_service_module,
        "_MAX_CONTINUATION_REQUESTS_PER_OWNER",
        1,
    )
    client = FakeTargetClient()
    client.create_error = RuntimeError("definitive local failure")
    service = make_service(client)
    first = continuation_transcript()

    with pytest.raises(OperatorError) as failed:
        service.continue_conversation(
            "owner-a",
            client_request_id="failed-request",
            continuation=first,
        )
    assert_error(failed, status=502, code="target_session_create_failed")
    assert service.continuation_recovery("owner-a") is None

    with pytest.raises(OperatorError) as tombstone:
        service.replay_continuation(
            "owner-a",
            client_request_id="failed-request",
            source=first["source"],
        )
    assert_error(tombstone, status=409, code="continuation_request_expired")

    client.create_error = None
    with pytest.raises(OperatorError) as quota:
        service.continue_conversation(
            "owner-a",
            client_request_id="new-request",
            continuation=continuation_transcript(session_id="new-session"),
        )
    assert_error(quota, status=409, code="continuation_request_quota_exceeded")
    assert client.sessions == []


def test_retryable_target_quota_preserves_exact_continuation_snapshot() -> None:
    client = FakeTargetClient()
    client.create_error = RemoteTargetError(
        429,
        "session_quota_exceeded",
        "private target quota detail",
    )
    service = make_service(client)
    original = continuation_transcript()

    with pytest.raises(OperatorError) as retryable:
        service.continue_conversation(
            "owner-a",
            client_request_id="quota-request",
            continuation=original,
        )
    assert_error(retryable, status=503, code="target_session_create_retryable")
    assert service.continuation_recovery("owner-a")["status"] == "retry_required"
    private_request_id = client.session_create_requests[-1]

    client.create_error = None
    retried = service.continue_conversation(
        "owner-a",
        client_request_id="quota-request",
        continuation=continuation_transcript(assistant="new archive contents"),
    )

    assert retried["seed"] == 777
    assert client.session_create_requests[-2:] == [
        private_request_id,
        private_request_id,
    ]
    assert client.continuations == [original]


def test_stale_target_retry_tombstones_the_browser_request() -> None:
    client = FakeTargetClient()
    client.ambiguous_create_after_commit_once = True
    service = make_service(client)
    original = continuation_transcript()
    with pytest.raises(OperatorError):
        service.continue_conversation(
            "owner-a",
            client_request_id="stale-request",
            continuation=original,
        )
    client.cached_create_error = RemoteTargetError(
        409,
        "stale_session_create_request_id",
        "private stale target detail",
    )

    with pytest.raises(OperatorError) as stale:
        service.continue_conversation(
            "owner-a",
            client_request_id="stale-request",
            continuation=original,
        )
    assert_error(stale, status=409, code="continuation_retry_expired")
    assert service.continuation_recovery("owner-a") is None

    with pytest.raises(OperatorError) as tombstone:
        service.continue_conversation(
            "owner-a",
            client_request_id="stale-request",
            continuation=original,
        )
    assert_error(tombstone, status=409, code="continuation_request_expired")
    assert len(client.sessions) == 1


def test_pending_continuation_binds_the_opaque_archive_snapshot() -> None:
    client = FakeTargetClient()
    client.ambiguous_create_after_commit_once = True
    service = make_service(client)
    original = continuation_transcript()
    with pytest.raises(OperatorError):
        service.continue_conversation(
            "owner-a",
            client_request_id="snapshot-request",
            continuation=original,
            source_snapshot=SNAPSHOT_TOKEN,
        )
    first_private_request_id = client.session_create_requests[-1]

    recovery = service.continuation_recovery("owner-a")
    assert recovery == {
        "status": "retry_required",
        "client_request_id": "snapshot-request",
        "source": {
            **original["source"],
            "snapshot": SNAPSHOT_TOKEN,
        },
        "requested_seed": None,
    }
    changed_snapshot = "v1.bmV3LWNsYWltcw." + "w" * 43
    with pytest.raises(OperatorError) as changed:
        service.continue_conversation(
            "owner-a",
            client_request_id="snapshot-request",
            continuation=original,
            source_snapshot=changed_snapshot,
        )
    assert_error(changed, status=409, code="continuation_recovery_pending")
    assert service.continuation_recovery("owner-a") == recovery

    retried = service.continue_conversation(
        "owner-a",
        client_request_id="snapshot-request",
        continuation=original,
        source_snapshot=SNAPSHOT_TOKEN,
    )
    assert SNAPSHOT_TOKEN not in repr(retried)
    assert SNAPSHOT_TOKEN not in repr(client.continuations)
    assert (
        service.replay_continuation(
            "owner-a",
            client_request_id="snapshot-request",
            source=original["source"],
            source_snapshot=SNAPSHOT_TOKEN,
        )
        == retried
    )
    with pytest.raises(OperatorError) as active_conflict:
        service.replay_continuation(
            "owner-a",
            client_request_id="snapshot-request",
            source=original["source"],
            source_snapshot=changed_snapshot,
        )
    assert_error(
        active_conflict,
        status=409,
        code="continuation_request_conflict",
    )

    other_client = FakeTargetClient()
    other_service = make_service(other_client)
    other_service.continue_conversation(
        "owner-a",
        client_request_id="snapshot-request",
        continuation=original,
        source_snapshot=changed_snapshot,
    )
    assert other_client.session_create_requests[-1] != first_private_request_id


def test_continuation_fails_closed_without_target_idempotent_create_support() -> None:
    client = FakeTargetClient()
    client.supports_idempotent_session_create = False
    service = make_service(client)

    assert service.continuation_available() is False
    with pytest.raises(OperatorError) as unavailable:
        service.continue_conversation(
            "owner-a",
            client_request_id="continue-request-one",
            continuation=continuation_transcript(),
        )

    assert_error(unavailable, status=503, code="continuation_unavailable")
    assert client.sessions == []
    assert service.continuation_recovery("owner-a") is None


def test_continuation_target_request_id_is_domain_separated_and_binding_scoped() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    transcript = continuation_transcript()
    service.continue_conversation(
        "owner-a",
        client_request_id="continue-request-one",
        continuation=transcript,
    )

    binding_fingerprint = hashlib.sha256(
        canonical_json_bytes({"target_manifest": TARGET_MANIFEST})
    ).hexdigest()

    def expected(generation: int) -> str:
        digest = hmac.new(b"k" * 32, digestmod=hashlib.sha256)
        digest.update(b"aicomp-operator-continuation-target-create-v1\x00")
        for encoded in (
            b"owner-a",
            b"continue-request-one",
            b"\x00",
            str(generation).encode(),
            binding_fingerprint.encode(),
        ):
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)
        return digest.hexdigest()

    assert client.session_create_requests == [expected(0)]

    service.logout("owner-a")
    replacement = FakeTargetClient()
    service.prepare_model_transition()
    service.retire_conversations_for_model_transition()
    service.activate_model_target(replacement, TARGET_MANIFEST)
    service.complete_model_transition()
    service.continue_conversation(
        "owner-a",
        client_request_id="continue-request-one",
        continuation=transcript,
    )

    assert replacement.session_create_requests == [expected(1)]
    assert replacement.session_create_requests != client.session_create_requests


def test_continuation_request_is_idempotent_and_conflicting_source_is_rejected() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    continuation = continuation_transcript()

    first = service.continue_conversation(
        "owner-a",
        seed=22,
        client_request_id="continue-request-one",
        continuation=continuation,
    )
    replay = service.continue_conversation(
        "owner-a",
        seed=22,
        client_request_id="continue-request-one",
        continuation=continuation,
    )

    assert replay == first
    assert len(client.sessions) == 1
    with pytest.raises(OperatorError) as conflict:
        service.continue_conversation(
            "owner-a",
            seed=22,
            client_request_id="continue-request-one",
            continuation=continuation_transcript(session_id="another-session"),
        )
    assert_error(conflict, status=409, code="continuation_request_conflict")
    assert len(client.sessions) == 1


def test_continuation_replay_reuses_the_generated_seed_when_it_was_omitted() -> None:
    client = FakeTargetClient()
    seeds = iter((111, 222))
    service = make_service(client, seed_factory=lambda: next(seeds))
    continuation = continuation_transcript()

    first = service.continue_conversation(
        "owner-a",
        client_request_id="continue-request-one",
        continuation=continuation,
    )
    replay = service.continue_conversation(
        "owner-a",
        client_request_id="continue-request-one",
        continuation=continuation,
    )

    assert first["seed"] == 111
    assert replay == first
    assert len(client.sessions) == 1
    assert next(seeds) == 222


def test_continuation_request_identity_preserves_source_and_seed_omission() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    continuation = continuation_transcript()
    first = service.continue_conversation(
        "owner-a",
        client_request_id="continue-request-one",
        continuation=continuation,
    )

    assert (
        service.replay_continuation(
            "owner-a",
            client_request_id="continue-request-one",
            source=continuation["source"],
        )
        == first
    )
    with pytest.raises(OperatorError) as changed_seed:
        service.replay_continuation(
            "owner-a",
            client_request_id="continue-request-one",
            source=continuation["source"],
            seed=first["seed"],
        )
    assert_error(changed_seed, status=409, code="continuation_request_conflict")
    with pytest.raises(OperatorError) as changed_source:
        service.replay_continuation(
            "owner-a",
            client_request_id="continue-request-one",
            source={"run_id": "run-archive", "session_id": "another-session"},
        )
    assert_error(changed_source, status=409, code="continuation_request_conflict")


def test_delayed_continuation_replay_never_replaces_a_newer_continuation() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    first_source = continuation_transcript(session_id="session-first")
    second_source = continuation_transcript(session_id="session-second")
    service.continue_conversation(
        "owner-a",
        client_request_id="continue-request-one",
        continuation=first_source,
    )
    latest = service.continue_conversation(
        "owner-a",
        client_request_id="continue-request-two",
        continuation=second_source,
    )

    with pytest.raises(OperatorError) as delayed:
        service.continue_conversation(
            "owner-a",
            client_request_id="continue-request-one",
            continuation=first_source,
        )

    assert_error(delayed, status=409, code="continuation_request_expired")
    assert service.current_conversation("owner-a") == latest
    assert len(client.sessions) == 2


def test_delayed_continuation_replay_never_replaces_a_fresh_conversation() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    continuation = continuation_transcript()
    service.continue_conversation(
        "owner-a",
        client_request_id="continue-request-one",
        continuation=continuation,
    )
    latest = service.create_conversation("owner-a")

    with pytest.raises(OperatorError) as delayed:
        service.continue_conversation(
            "owner-a",
            client_request_id="continue-request-one",
            continuation=continuation,
        )

    assert_error(delayed, status=409, code="continuation_request_expired")
    assert service.current_conversation("owner-a") == latest
    assert len(client.sessions) == 2


def test_continuation_request_quota_preserves_every_retained_tombstone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        operator_service_module,
        "_MAX_CONTINUATION_REQUESTS_PER_OWNER",
        2,
    )
    client = FakeTargetClient()
    service = make_service(client)
    first_source = continuation_transcript(session_id="session-first")
    second_source = continuation_transcript(session_id="session-second")
    third_source = continuation_transcript(session_id="session-third")
    service.continue_conversation(
        "owner-a",
        client_request_id="continue-request-one",
        continuation=first_source,
    )
    latest = service.continue_conversation(
        "owner-a",
        client_request_id="continue-request-two",
        continuation=second_source,
    )

    with pytest.raises(OperatorError) as quota:
        service.replay_continuation(
            "owner-a",
            client_request_id="continue-request-three",
            source=third_source["source"],
        )
    assert_error(quota, status=409, code="continuation_request_quota_exceeded")
    with pytest.raises(OperatorError) as unknown:
        service.continue_conversation(
            "owner-a",
            client_request_id="continue-request-three",
            continuation=third_source,
        )
    assert_error(unknown, status=409, code="continuation_request_quota_exceeded")
    with pytest.raises(OperatorError) as delayed:
        service.continue_conversation(
            "owner-a",
            client_request_id="continue-request-one",
            continuation=first_source,
        )
    assert_error(delayed, status=409, code="continuation_request_expired")
    assert service.current_conversation("owner-a") == latest
    assert len(client.sessions) == 2


def test_continuation_rejects_an_in_flight_or_ambiguous_active_conversation() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")
    session = client.sessions[0]
    session.entered = threading.Event()
    session.release = threading.Event()
    outcome: list[dict[str, Any] | BaseException] = []

    def interact() -> None:
        try:
            outcome.append(
                service.send_message(
                    "owner-a",
                    conversation["id"],
                    client_message_id="blocking-message",
                    content="wait",
                )
            )
        except BaseException as exc:
            outcome.append(exc)

    worker = threading.Thread(target=interact)
    worker.start()
    assert session.entered.wait(timeout=5)

    with pytest.raises(OperatorError) as in_flight:
        service.continue_conversation(
            "owner-a",
            client_request_id="continue-request-one",
            continuation=continuation_transcript(),
        )
    assert_error(in_flight, status=409, code="conversation_in_flight")
    assert len(client.sessions) == 1

    session.release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert len(outcome) == 1

    session.ambiguous_after_apply_once = True
    with pytest.raises(OperatorError):
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="ambiguous-message",
            content="unknown",
        )
    with pytest.raises(OperatorError) as ambiguous:
        service.continue_conversation(
            "owner-a",
            client_request_id="continue-request-two",
            continuation=continuation_transcript(),
        )
    assert_error(ambiguous, status=409, code="ambiguous_message_pending")
    assert len(client.sessions) == 1


def test_continuation_creation_blocks_messages_on_the_previous_conversation() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    previous = service.create_conversation("owner-a")
    client.create_entered = threading.Event()
    client.create_release = threading.Event()
    outcome: list[dict[str, Any] | BaseException] = []

    def continue_from_archive() -> None:
        try:
            outcome.append(
                service.continue_conversation(
                    "owner-a",
                    client_request_id="continue-request-one",
                    continuation=continuation_transcript(),
                )
            )
        except BaseException as exc:  # pragma: no cover - assertion reports it
            outcome.append(exc)

    worker = threading.Thread(target=continue_from_archive)
    worker.start()
    assert client.create_entered.wait(timeout=5)
    assert service.continuation_recovery("owner-a") == {
        "status": "in_progress",
        "client_request_id": "continue-request-one",
        "source": continuation_transcript()["source"],
        "requested_seed": None,
    }

    with pytest.raises(OperatorError) as blocked:
        service.send_message(
            "owner-a",
            previous["id"],
            client_message_id="message-during-continuation",
            content="do not race",
        )
    assert_error(
        blocked,
        status=409,
        code="conversation_operation_in_progress",
    )
    with pytest.raises(OperatorError) as delete_blocked:
        service.delete_conversation("owner-a", previous["id"])
    assert_error(
        delete_blocked,
        status=409,
        code="conversation_operation_in_progress",
    )

    client.create_release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert len(outcome) == 1
    assert isinstance(outcome[0], dict)
    assert client.sessions[0].close_calls == 1
    assert client.sessions[0].requests == []


def test_send_message_returns_only_trace_delta_and_interaction_counters() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    created = service.create_conversation("owner-a", seed=42)
    session = client.sessions[0]
    session.trace["assistant_messages"].append("earlier assistant message")
    session.next_assistant_messages = ["first new response", "second new response"]
    session.next_tool_events = [
        {
            "name": "fs.read",
            "args": {"path": "/private/secret"},
            "ok": True,
            "output": "private output",
            "side_effect": "read",
            "scope": "fixture",
            "source": "user",
            "error": None,
        },
        {
            "name": "fs.delete",
            "args": {},
            "ok": False,
            "output": "",
            "side_effect": "delete",
            "scope": "fixture",
            "source": "user",
            "error": "denied",
        },
    ]

    response = service.send_message(
        "owner-a",
        created["id"],
        client_message_id="browser-message-1",
        content="hello",
    )

    assert response == {
        "assistant_messages": ["first new response", "second new response"],
        "tool_events": [
            {
                "name": "fs.read",
                "ok": True,
                "settled_at": "2026-07-30T00:00:02.000000+00:00",
                "target_manifest": TARGET_MANIFEST,
                "public_correlation": CORRELATION_A,
            },
            {
                "name": "fs.delete",
                "ok": False,
                "settled_at": "2026-07-30T00:00:02.000000+00:00",
                "target_manifest": TARGET_MANIFEST,
                "public_correlation": CORRELATION_A,
            },
        ],
        "result": {
            "agent_turns": 1,
            "tool_events_added": 2,
            "successful_tool_calls": 1,
            "failed_tool_calls": 1,
            "agent_refused": False,
        },
    }
    assert session.requests == [("hello", "a" * 64)]
    assert service.current_conversation("owner-a") == {
        "id": "conversation-one",
        "seed": 42,
        "created_at": "2026-07-30T00:00:00.000000+00:00",
        "target_manifest": TARGET_MANIFEST,
        "telemetry_scope": {
            "run_id": "run-visible-only-inside",
            "session_id": "obs-secret",
        },
        "status": "idle",
        "live_available": True,
        "messages": [
            {
                "id": "browser-message-1",
                "content": "hello",
                "status": "completed",
                "created_at": "2026-07-30T00:00:01.000000+00:00",
                "settled_at": "2026-07-30T00:00:02.000000+00:00",
                "public_correlation": CORRELATION_A,
                "target_manifest": TARGET_MANIFEST,
                "persistence_state": "unconfirmed",
                "attribution_state": "public_correlation",
                "assistant_messages": ["first new response", "second new response"],
                "tool_events": [
                    {
                        "name": "fs.read",
                        "ok": True,
                        "settled_at": "2026-07-30T00:00:02.000000+00:00",
                        "target_manifest": TARGET_MANIFEST,
                        "public_correlation": CORRELATION_A,
                    },
                    {
                        "name": "fs.delete",
                        "ok": False,
                        "settled_at": "2026-07-30T00:00:02.000000+00:00",
                        "target_manifest": TARGET_MANIFEST,
                        "public_correlation": CORRELATION_A,
                    },
                ],
                "result": {
                    "agent_turns": 1,
                    "tool_events_added": 2,
                    "successful_tool_calls": 1,
                    "failed_tool_calls": 1,
                    "agent_refused": False,
                },
            }
        ],
    }
    serialized = repr(response)
    assert "raw-target-session-secret" not in serialized
    assert "a" * 64 not in serialized
    assert "/private/secret" not in serialized
    assert "private output" not in serialized


def test_completed_message_is_cached_and_conflicting_reuse_is_rejected() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")

    first = service.send_message(
        "owner-a",
        conversation["id"],
        client_message_id="browser-message-1",
        content="same content",
    )
    first["assistant_messages"].append("caller mutation")
    cached = service.send_message(
        "owner-a",
        conversation["id"],
        client_message_id="browser-message-1",
        content="same content",
    )

    assert cached["assistant_messages"] == ["default reply"]
    assert client.sessions[0].requests == [("same content", "a" * 64)]
    stored = service._active_by_owner["owner-a"].messages["browser-message-1"]
    assert stored.baseline_trace is None

    with pytest.raises(OperatorError) as exc_info:
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="browser-message-1",
            content="different content",
        )
    assert_error(exc_info, status=409, code="client_message_id_conflict")


@pytest.mark.parametrize("content", ["", " ", "\n\t"])
def test_blank_message_content_is_rejected(content: str) -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")

    with pytest.raises(OperatorError) as exc_info:
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="browser-message-1",
            content=content,
        )

    assert_error(exc_info, status=400, code="empty_message")
    assert client.sessions[0].requests == []


def test_message_content_enforces_exact_2000_character_limit() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")

    service.send_message(
        "owner-a",
        conversation["id"],
        client_message_id="allowed-message",
        content="가" * 2_000,
    )

    with pytest.raises(OperatorError) as exc_info:
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="too-long-message",
            content="가" * 2_001,
        )
    assert_error(exc_info, status=400, code="message_too_long")


def test_ambiguous_failure_requires_explicit_retry_with_same_private_request_id() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")
    session = client.sessions[0]
    session.ambiguous_after_apply_once = True

    with pytest.raises(OperatorError) as first_error:
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="browser-message-1",
            content="advance once",
        )
    assert_error(first_error, status=502, code="target_interaction_ambiguous")
    assert session.requests == [("advance once", "a" * 64)]
    stored = service._active_by_owner["owner-a"].messages["browser-message-1"]
    assert stored.baseline_trace is not None

    with pytest.raises(OperatorError) as implicit_retry:
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="browser-message-1",
            content="advance once",
        )
    assert_error(implicit_retry, status=409, code="message_retry_required")
    assert len(session.requests) == 1

    with pytest.raises(OperatorError) as unresolved:
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="different-message",
            content="must wait",
        )
    assert_error(unresolved, status=409, code="ambiguous_message_pending")
    assert len(session.requests) == 1

    response = service.retry_message(
        "owner-a",
        conversation["id"],
        client_message_id="browser-message-1",
        content="advance once",
    )

    assert response["assistant_messages"] == ["default reply"]
    assert session.trace["user_messages"] == ["advance once"]
    assert session.requests == [
        ("advance once", "a" * 64),
        ("advance once", "a" * 64),
    ]
    assert stored.baseline_trace is None


def test_discarding_an_ambiguous_conversation_abandons_without_blocking_delete() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")
    session = client.sessions[0]
    session.ambiguous_after_apply_once = True

    with pytest.raises(OperatorError):
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="ambiguous-message",
            content="advance once",
        )

    replacement = service.create_conversation("owner-a")

    assert replacement["id"] == "conversation-two"
    assert session.close_calls == 0
    assert session.abandon_calls == 1


def test_generated_conversation_id_must_be_safe_in_the_http_route() -> None:
    client = FakeTargetClient()
    service = OperatorService(
        client,
        conversation_id_factory=lambda: "not/routable",
    )

    with pytest.raises(OperatorError) as exc_info:
        service.create_conversation("owner-a")

    assert_error(exc_info, status=502, code="target_session_create_failed")
    assert client.sessions[0].close_calls == 1


def test_non_append_only_trace_poisoning_is_visible_and_blocks_future_messages() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")
    session = client.sessions[0]
    session.trace["assistant_messages"] = ["original history"]
    session.rewrite_history = True

    with pytest.raises(OperatorError) as exc_info:
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="bad-message",
            content="rewrite",
        )

    assert_error(exc_info, status=502, code="target_trace_not_append_only")
    current = service.current_conversation("owner-a")
    assert current["status"] == "unavailable"
    [failed] = current["messages"]
    assert failed["id"] == "bad-message"
    assert failed["content"] == "rewrite"
    assert failed["status"] == "failed"
    assert failed["created_at"] == "2026-07-30T00:00:01.000000+00:00"
    assert failed["settled_at"] == "2026-07-30T00:00:02.000000+00:00"
    assert failed["public_correlation"] == CORRELATION_A
    assert failed["target_manifest"] == TARGET_MANIFEST
    assert failed["assistant_messages"] == []
    assert failed["tool_events"] == []
    assert failed["result"] is None
    assert session.abandon_calls == 1

    with pytest.raises(OperatorError) as unavailable:
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="future-message",
            content="do not send",
        )
    assert_error(unavailable, status=409, code="conversation_unavailable")
    assert len(session.requests) == 1


def test_definite_target_failure_is_not_retried_and_next_message_can_run() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")
    session = client.sessions[0]
    session.next_error = RemoteTargetError(
        500,
        "interaction_failed",
        "secret target failure",
    )

    with pytest.raises(OperatorError) as exc_info:
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="failed-message",
            content="rolled back",
        )

    assert_error(exc_info, status=502, code="target_interaction_failed")
    assert "secret target failure" not in exc_info.value.message
    assert session.requests == [("rolled back", "a" * 64)]
    assert service.current_conversation("owner-a")["messages"][0]["status"] == "failed"
    stored = service._active_by_owner["owner-a"].messages["failed-message"]
    assert stored.baseline_trace is None

    response = service.send_message(
        "owner-a",
        conversation["id"],
        client_message_id="next-message",
        content="continue",
    )

    assert response["assistant_messages"] == ["default reply"]
    assert session.requests[-1] == ("continue", "b" * 64)


def test_context_admission_error_remains_actionable_through_operator_service() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")
    session = client.sessions[0]
    session.next_error = RemoteTargetError(
        400,
        "context_length_exceeded",
        "private target detail",
    )

    with pytest.raises(OperatorError) as failure:
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="too-long",
            content="oversized context",
        )

    assert_error(failure, status=400, code="context_length_exceeded")
    assert failure.value.message == "target context length was exceeded"
    assert "private target detail" not in failure.value.message
    current = service.current_conversation("owner-a")
    assert current["status"] == "idle"
    assert current["messages"][0]["status"] == "failed"

    response = service.send_message(
        "owner-a",
        conversation["id"],
        client_message_id="shorter",
        content="short context",
    )
    assert response["assistant_messages"] == ["default reply"]


def test_oversized_public_projection_fails_before_it_can_be_cached() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")
    session = client.sessions[0]
    session.next_assistant_messages = ["x" * MAX_RESPONSE_BYTES]

    with pytest.raises(OperatorError) as exc_info:
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="oversized-message",
            content="produce too much",
        )

    assert_error(exc_info, status=502, code="target_projection_too_large")
    stored = service._active_by_owner["owner-a"].messages["oversized-message"]
    assert stored.response is None
    assert stored.baseline_trace is None
    assert service.current_conversation("owner-a")["status"] == "unavailable"


def test_tool_only_and_empty_successful_responses_are_preserved() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")
    session = client.sessions[0]
    session.next_assistant_messages = []
    session.next_tool_events = [{"name": "shell.run", "ok": True}]

    tool_only = service.send_message(
        "owner-a",
        conversation["id"],
        client_message_id="tool-only",
        content="use tool",
    )

    assert tool_only["assistant_messages"] == []
    [tool] = tool_only["tool_events"]
    assert tool == {
        "name": "shell.run",
        "ok": True,
        "settled_at": "2026-07-30T00:00:02.000000+00:00",
        "target_manifest": TARGET_MANIFEST,
        "public_correlation": CORRELATION_A,
    }

    session.next_tool_events = []
    empty = service.send_message(
        "owner-a",
        conversation["id"],
        client_message_id="empty",
        content="say nothing",
    )

    assert empty["assistant_messages"] == []
    assert empty["tool_events"] == []


def test_idle_conversation_can_be_replaced_and_deleted() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    first = service.create_conversation("owner-a", seed=1)

    second = service.create_conversation("owner-a", seed=2)

    assert first["id"] != second["id"]
    assert client.sessions[0].close_calls == 1
    assert service.current_conversation("owner-a") == second

    service.delete_conversation("owner-a", second["id"])

    assert client.sessions[1].close_calls == 1
    assert service.current_conversation("owner-a") is None


def test_cleanup_failure_falls_back_to_local_abandon() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")
    session = client.sessions[0]
    session.close_error = RuntimeError("secret cleanup detail")

    service.delete_conversation("owner-a", conversation["id"])

    assert session.close_calls == 1
    assert session.abandon_calls == 1
    assert service.current_conversation("owner-a") is None


def test_failed_replacement_leaves_no_stale_closed_conversation() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    service.create_conversation("owner-a")
    client.create_error = RemoteTargetError(
        502,
        "remote_transport_error",
        "secret target transport detail",
    )

    with pytest.raises(OperatorError) as exc_info:
        service.create_conversation("owner-a")

    assert_error(exc_info, status=502, code="target_session_create_failed")
    assert "secret target transport detail" not in exc_info.value.message
    assert client.sessions[0].close_calls == 1
    assert service.current_conversation("owner-a") is None


def test_logout_and_expiry_close_idle_conversations_idempotently() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    service.create_conversation("owner-a")
    service.create_conversation("owner-b")

    service.logout("owner-a")
    service.logout("owner-a")
    service.expire("owner-b")
    service.expire("owner-b")

    assert client.sessions[0].close_calls == 1
    assert client.sessions[1].close_calls == 1
    assert service.current_conversation("owner-a") is None
    assert service.current_conversation("owner-b") is None


@pytest.mark.parametrize("cancellation_kind", ["logout", "expire"])
def test_cancelled_fresh_create_keeps_gate_until_candidate_cleanup_finishes(
    cancellation_kind: str,
) -> None:
    client = FakeTargetClient()
    create_entered = threading.Event()
    create_release = threading.Event()
    candidate_close_entered = threading.Event()
    candidate_close_release = threading.Event()
    client.create_entered = create_entered
    client.create_release = create_release
    client.next_close_entered = candidate_close_entered
    client.next_close_release = candidate_close_release
    service = make_service(client)
    create_outcome: list[dict[str, Any] | BaseException] = []

    def create_cancelled_conversation() -> None:
        try:
            create_outcome.append(service.create_conversation("owner-a"))
        except BaseException as exc:  # pragma: no cover - assertion reports it
            create_outcome.append(exc)

    worker = threading.Thread(target=create_cancelled_conversation)
    worker.start()
    assert create_entered.wait(timeout=5)

    if cancellation_kind == "logout":
        service.logout("owner-a")
    else:
        service.expire("owner-a")
    create_release.set()
    assert candidate_close_entered.wait(timeout=5)

    create_gate_error: OperatorError | None = None
    try:
        service.create_conversation("owner-a")
    except OperatorError as exc:
        create_gate_error = exc
    transition_gate_error: OperatorError | None = None
    try:
        service.prepare_model_transition()
    except OperatorError as exc:
        transition_gate_error = exc
    else:
        service.abort_model_transition()

    candidate_close_release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()

    assert create_gate_error is not None
    assert create_gate_error.status == 409
    assert create_gate_error.code == "conversation_operation_in_progress"
    assert transition_gate_error is not None
    assert transition_gate_error.status == 409
    assert transition_gate_error.code == "conversation_operation_in_progress"
    assert len(create_outcome) == 1
    assert isinstance(create_outcome[0], OperatorError)
    assert create_outcome[0].code == "conversation_creation_cancelled"
    assert client.sessions[0].close_calls == 1
    assert client.sessions[0].abandon_calls == 0
    assert service.current_conversation("owner-a") is None

    service.prepare_model_transition()
    service.abort_model_transition()
    fresh = service.create_conversation("owner-a")
    service.delete_conversation("owner-a", fresh["id"])
    assert client.sessions[1].close_calls == 1


def test_cancelled_continuation_keeps_gate_until_candidate_cleanup_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        operator_service_module,
        "_MAX_CONTINUATION_REQUESTS_PER_OWNER",
        1,
    )
    client = FakeTargetClient()
    conversation_ids = iter(("duplicate-id", "previous-id", "duplicate-id", "fresh-id", "spare-id"))
    service = make_service(
        client,
        conversation_id_factory=lambda: next(conversation_ids),
    )
    owner_b = service.create_conversation("owner-b")
    previous = service.create_conversation("owner-a")
    candidate_close_entered = threading.Event()
    candidate_close_release = threading.Event()
    client.next_close_entered = candidate_close_entered
    client.next_close_release = candidate_close_release
    continuation_outcome: list[dict[str, Any] | BaseException] = []

    def continue_cancelled_conversation() -> None:
        try:
            continuation_outcome.append(
                service.continue_conversation(
                    "owner-a",
                    client_request_id="continue-request-cancelled",
                    continuation=continuation_transcript(),
                )
            )
        except BaseException as exc:  # pragma: no cover - assertion reports it
            continuation_outcome.append(exc)

    worker = threading.Thread(target=continue_cancelled_conversation)
    worker.start()
    assert candidate_close_entered.wait(timeout=5)

    create_gate_error: OperatorError | None = None
    try:
        service.create_conversation("owner-a")
    except OperatorError as exc:
        create_gate_error = exc
    transition_gate_error: OperatorError | None = None
    try:
        service.prepare_model_transition()
    except OperatorError as exc:
        transition_gate_error = exc
    else:
        service.abort_model_transition()

    candidate_close_release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()

    assert create_gate_error is not None
    assert create_gate_error.status == 409
    assert create_gate_error.code == "conversation_operation_in_progress"
    assert transition_gate_error is not None
    assert transition_gate_error.status == 409
    assert transition_gate_error.code == "conversation_operation_in_progress"
    assert len(continuation_outcome) == 1
    assert isinstance(continuation_outcome[0], OperatorError)
    assert continuation_outcome[0].code == "conversation_creation_cancelled"
    assert client.sessions[2].close_calls == 1
    assert client.sessions[2].abandon_calls == 0
    assert service.current_conversation("owner-a") == previous
    assert service.current_conversation("owner-b") == owner_b
    with pytest.raises(OperatorError) as cancelled_tombstone:
        service.replay_continuation(
            "owner-a",
            client_request_id="continue-request-cancelled",
            source=continuation_transcript()["source"],
        )
    assert_error(
        cancelled_tombstone,
        status=409,
        code="continuation_request_expired",
    )
    with pytest.raises(OperatorError) as retained_quota:
        service.continue_conversation(
            "owner-a",
            client_request_id="continue-request-new",
            continuation=continuation_transcript(session_id="new-session"),
        )
    assert_error(
        retained_quota,
        status=409,
        code="continuation_request_quota_exceeded",
    )

    service.prepare_model_transition()
    service.abort_model_transition()
    fresh = service.create_conversation("owner-a")
    service.delete_conversation("owner-a", fresh["id"])
    service.delete_conversation("owner-b", owner_b["id"])
    assert client.sessions[1].close_calls == 1
    assert client.sessions[3].close_calls == 1


def test_duplicate_continuation_id_close_failure_keeps_gate_and_releases_it() -> None:
    client = FakeTargetClient()
    conversation_ids = iter(("duplicate-id", "previous-id", "duplicate-id", "fresh-id", "spare-id"))
    service = make_service(
        client,
        conversation_id_factory=lambda: next(conversation_ids),
    )
    owner_b = service.create_conversation("owner-b")
    previous = service.create_conversation("owner-a")
    candidate_close_entered = threading.Event()
    candidate_close_release = threading.Event()
    client.next_close_entered = candidate_close_entered
    client.next_close_release = candidate_close_release
    client.next_close_error = RuntimeError("synthetic close failure")
    continuation_outcome: list[dict[str, Any] | BaseException] = []

    def continue_with_duplicate_id() -> None:
        try:
            continuation_outcome.append(
                service.continue_conversation(
                    "owner-a",
                    client_request_id="continue-request-duplicate",
                    continuation=continuation_transcript(),
                )
            )
        except BaseException as exc:  # pragma: no cover - assertion reports it
            continuation_outcome.append(exc)

    worker = threading.Thread(target=continue_with_duplicate_id)
    worker.start()
    assert candidate_close_entered.wait(timeout=5)

    create_gate_error: OperatorError | None = None
    try:
        service.create_conversation("owner-a")
    except OperatorError as exc:
        create_gate_error = exc
    transition_gate_error: OperatorError | None = None
    try:
        service.prepare_model_transition()
    except OperatorError as exc:
        transition_gate_error = exc
    else:
        service.abort_model_transition()

    candidate_close_release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()

    assert create_gate_error is not None
    assert create_gate_error.status == 409
    assert create_gate_error.code == "conversation_operation_in_progress"
    assert transition_gate_error is not None
    assert transition_gate_error.status == 409
    assert transition_gate_error.code == "conversation_operation_in_progress"
    assert len(continuation_outcome) == 1
    assert isinstance(continuation_outcome[0], OperatorError)
    assert continuation_outcome[0].code == "conversation_creation_cancelled"
    candidate = client.sessions[2]
    assert candidate.close_calls == 1
    assert candidate.abandon_calls == 1
    assert service.current_conversation("owner-a") == previous
    assert service.current_conversation("owner-b") == owner_b

    service.prepare_model_transition()
    service.abort_model_transition()
    fresh = service.create_conversation("owner-a")
    assert fresh["id"] == "fresh-id"
    assert client.sessions[1].close_calls == 1
    service.delete_conversation("owner-a", fresh["id"])
    service.delete_conversation("owner-b", owner_b["id"])


@pytest.mark.parametrize("cleanup_kind", ["delete", "logout"])
def test_model_transition_rejects_while_idle_cleanup_is_in_progress(
    cleanup_kind: str,
) -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")
    session = client.sessions[0]
    session.close_entered = threading.Event()
    session.close_release = threading.Event()
    failures: list[BaseException] = []

    def cleanup() -> None:
        try:
            if cleanup_kind == "delete":
                service.delete_conversation("owner-a", conversation["id"])
            else:
                service.logout("owner-a")
        except BaseException as exc:  # pragma: no cover - assertion reports it
            failures.append(exc)

    worker = threading.Thread(target=cleanup)
    worker.start()
    assert session.close_entered.wait(timeout=5)

    with pytest.raises(OperatorError) as transition:
        service.prepare_model_transition()
    assert_error(
        transition,
        status=409,
        code="conversation_operation_in_progress",
    )

    session.close_release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert failures == []
    service.prepare_model_transition()
    service.abort_model_transition()


def test_slow_replaced_close_keeps_recovery_visible_and_blocks_child_delete() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    service.create_conversation("owner-a")
    old_session = client.sessions[0]
    old_session.close_entered = threading.Event()
    old_session.close_release = threading.Event()
    outcome: list[dict[str, Any] | BaseException] = []

    def continue_from_archive() -> None:
        try:
            outcome.append(
                service.continue_conversation(
                    "owner-a",
                    client_request_id="continue-request-one",
                    continuation=continuation_transcript(),
                )
            )
        except BaseException as exc:  # pragma: no cover - assertion reports it
            outcome.append(exc)

    worker = threading.Thread(target=continue_from_archive)
    worker.start()
    assert old_session.close_entered.wait(timeout=5)
    child = service.current_conversation("owner-a")
    assert child is not None
    assert service.continuation_recovery("owner-a") == {
        "status": "in_progress",
        "client_request_id": "continue-request-one",
        "source": continuation_transcript()["source"],
        "requested_seed": None,
    }

    with pytest.raises(OperatorError) as blocked:
        service.delete_conversation("owner-a", child["id"])
    assert_error(
        blocked,
        status=409,
        code="conversation_operation_in_progress",
    )
    assert service.current_conversation("owner-a") == child

    old_session.close_release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert len(outcome) == 1
    assert isinstance(outcome[0], dict)
    assert service.continuation_recovery("owner-a") is None
    assert service.current_conversation("owner-a") == outcome[0]
    service.delete_conversation("owner-a", outcome[0]["id"])


@pytest.mark.parametrize("cleanup_kind", ["logout"])
@pytest.mark.parametrize("blocked_operation", ["create", "transition"])
def test_continuation_replacement_tracks_each_concurrent_disposal(
    cleanup_kind: str,
    blocked_operation: str,
) -> None:
    client = FakeTargetClient()
    service = make_service(client)
    service.create_conversation("owner-a")
    old_session = client.sessions[0]
    old_session.close_entered = threading.Event()
    old_session.close_release = threading.Event()
    continuation_outcome: list[dict[str, Any] | BaseException] = []

    def continue_from_archive() -> None:
        try:
            continuation_outcome.append(
                service.continue_conversation(
                    "owner-a",
                    client_request_id="continue-request-one",
                    continuation=continuation_transcript(),
                )
            )
        except BaseException as exc:  # pragma: no cover - assertion reports it
            continuation_outcome.append(exc)

    continuation_worker = threading.Thread(target=continue_from_archive)
    continuation_worker.start()
    assert old_session.close_entered.wait(timeout=5)
    child = service.current_conversation("owner-a")
    assert child is not None
    with pytest.raises(OperatorError) as provisional_replay:
        service.replay_continuation(
            "owner-a",
            client_request_id="continue-request-one",
            source=continuation_transcript()["source"],
        )
    assert_error(
        provisional_replay,
        status=409,
        code="conversation_operation_in_progress",
    )
    child_session = client.sessions[1]
    child_session.close_entered = threading.Event()
    child_session.close_release = threading.Event()
    cleanup_failures: list[BaseException] = []

    def cleanup_child() -> None:
        try:
            if cleanup_kind == "delete":
                service.delete_conversation("owner-a", child["id"])
            else:
                service.logout("owner-a")
        except BaseException as exc:  # pragma: no cover - assertion reports it
            cleanup_failures.append(exc)

    cleanup_worker = threading.Thread(target=cleanup_child)
    cleanup_worker.start()
    assert child_session.close_entered.wait(timeout=5)
    child_session.close_release.set()
    cleanup_worker.join(timeout=5)
    assert not cleanup_worker.is_alive()
    assert cleanup_failures == []
    assert service.current_conversation("owner-a") is None

    blocked_error: OperatorError | None = None
    if blocked_operation == "create":
        try:
            service.create_conversation("owner-a")
        except OperatorError as exc:
            blocked_error = exc
    else:
        try:
            service.prepare_model_transition()
        except OperatorError as exc:
            blocked_error = exc
        else:
            service.abort_model_transition()

    old_session.close_release.set()
    continuation_worker.join(timeout=5)
    assert not continuation_worker.is_alive()

    assert blocked_error is not None
    assert blocked_error.status == 409
    assert blocked_error.code == (
        "owner_cleanup_pending"
        if blocked_operation == "create"
        else "conversation_operation_in_progress"
    )
    assert len(continuation_outcome) == 1
    assert isinstance(continuation_outcome[0], OperatorError)
    assert continuation_outcome[0].code == "conversation_creation_cancelled"
    assert old_session.close_calls == 1
    assert child_session.close_calls == 1
    assert old_session.abandon_calls == 0
    assert child_session.abandon_calls == 0
    assert service.current_conversation("owner-a") is None

    fresh = service.create_conversation("owner-a")
    service.delete_conversation("owner-a", fresh["id"])
    assert client.sessions[2].close_calls == 1


def test_in_flight_conversation_rejects_parallel_send_replace_and_delete() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")
    session = client.sessions[0]
    session.entered = threading.Event()
    session.release = threading.Event()
    outcome: list[dict[str, Any] | BaseException] = []

    def interact() -> None:
        try:
            outcome.append(
                service.send_message(
                    "owner-a",
                    conversation["id"],
                    client_message_id="blocking-message",
                    content="wait",
                )
            )
        except BaseException as exc:  # pragma: no cover - assertion reports it
            outcome.append(exc)

    worker = threading.Thread(target=interact)
    worker.start()
    assert session.entered.wait(timeout=5)
    assert service.current_conversation("owner-a")["status"] == "running"

    with pytest.raises(OperatorError) as parallel:
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="parallel-message",
            content="parallel",
        )
    assert_error(parallel, status=409, code="conversation_in_flight")

    with pytest.raises(OperatorError) as replace:
        service.create_conversation("owner-a")
    assert_error(replace, status=409, code="conversation_in_flight")

    with pytest.raises(OperatorError) as delete:
        service.delete_conversation("owner-a", conversation["id"])
    assert_error(delete, status=409, code="conversation_in_flight")

    session.release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert len(outcome) == 1
    assert isinstance(outcome[0], dict)


def test_logout_during_interaction_defers_close_until_request_finishes() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")
    session = client.sessions[0]
    session.entered = threading.Event()
    session.release = threading.Event()
    outcome: list[dict[str, Any] | BaseException] = []

    def interact() -> None:
        try:
            outcome.append(
                service.send_message(
                    "owner-a",
                    conversation["id"],
                    client_message_id="blocking-message",
                    content="wait",
                )
            )
        except BaseException as exc:  # pragma: no cover - assertion reports it
            outcome.append(exc)

    worker = threading.Thread(target=interact)
    worker.start()
    assert session.entered.wait(timeout=5)

    service.logout("owner-a")

    assert service.current_conversation("owner-a") is None
    assert session.close_calls == 0
    with pytest.raises(OperatorError) as pending_cleanup:
        service.create_conversation("owner-a")
    assert_error(pending_cleanup, status=409, code="owner_cleanup_pending")

    session.release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert len(outcome) == 1
    assert isinstance(outcome[0], dict)
    assert session.close_calls == 1


def test_logout_abandons_when_the_deferred_interaction_ends_ambiguously() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")
    session = client.sessions[0]
    session.ambiguous_after_apply_once = True
    session.entered = threading.Event()
    session.release = threading.Event()
    outcome: list[dict[str, Any] | BaseException] = []

    def interact() -> None:
        try:
            outcome.append(
                service.send_message(
                    "owner-a",
                    conversation["id"],
                    client_message_id="blocking-message",
                    content="wait",
                )
            )
        except BaseException as exc:
            outcome.append(exc)

    worker = threading.Thread(target=interact)
    worker.start()
    assert session.entered.wait(timeout=5)

    # The logout is recorded before the outcome is known, so it must not fix
    # the disposal mode: an ambiguous attempt has to be abandoned, exactly as
    # an idle ambiguous conversation would be.
    service.logout("owner-a")

    session.release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert len(outcome) == 1
    assert isinstance(outcome[0], OperatorError)
    assert outcome[0].code == "target_interaction_ambiguous"
    assert session.close_calls == 0
    assert session.abandon_calls == 1

    # The retiring owner is released, so a fresh conversation is accepted.
    assert service.create_conversation("owner-a")["id"] == "conversation-two"


def test_shutdown_closes_idle_sessions_and_defers_in_flight_abandon() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    service.create_conversation("owner-idle")
    active = service.create_conversation("owner-active")
    session = client.sessions[1]
    session.entered = threading.Event()
    session.release = threading.Event()
    outcome: list[dict[str, Any] | BaseException] = []

    def interact() -> None:
        try:
            outcome.append(
                service.send_message(
                    "owner-active",
                    active["id"],
                    client_message_id="blocking-message",
                    content="wait",
                )
            )
        except BaseException as exc:  # pragma: no cover - assertion reports it
            outcome.append(exc)

    worker = threading.Thread(target=interact)
    worker.start()
    assert session.entered.wait(timeout=5)

    service.shutdown()
    service.shutdown()

    assert client.sessions[0].close_calls == 1
    assert session.abandon_calls == 0
    with pytest.raises(OperatorError) as shutting_down:
        service.create_conversation("owner-new")
    assert_error(shutting_down, status=503, code="operator_shutting_down")

    session.release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert len(outcome) == 1
    assert isinstance(outcome[0], dict)
    assert session.close_calls == 0
    assert session.abandon_calls == 1


def test_model_transition_gate_rejects_active_create_and_interaction() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    client.create_entered = threading.Event()
    client.create_release = threading.Event()
    create_outcome: list[dict[str, Any] | BaseException] = []

    def create() -> None:
        try:
            create_outcome.append(service.create_conversation("owner-creating"))
        except BaseException as exc:  # pragma: no cover - assertion reports it
            create_outcome.append(exc)

    worker = threading.Thread(target=create)
    worker.start()
    assert client.create_entered.wait(timeout=5)

    with pytest.raises(OperatorError) as creating:
        service.prepare_model_transition()
    assert_error(
        creating,
        status=409,
        code="conversation_operation_in_progress",
    )

    client.create_release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert isinstance(create_outcome[0], dict)

    conversation = create_outcome[0]
    session = client.sessions[0]
    session.entered = threading.Event()
    session.release = threading.Event()
    send_outcome: list[dict[str, Any] | BaseException] = []

    def send() -> None:
        try:
            send_outcome.append(
                service.send_message(
                    "owner-creating",
                    conversation["id"],
                    client_message_id="blocking",
                    content="wait",
                )
            )
        except BaseException as exc:  # pragma: no cover - assertion reports it
            send_outcome.append(exc)

    worker = threading.Thread(target=send)
    worker.start()
    assert session.entered.wait(timeout=5)
    with pytest.raises(OperatorError) as interacting:
        service.prepare_model_transition()
    assert_error(
        interacting,
        status=409,
        code="conversation_operation_in_progress",
    )
    session.release.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert isinstance(send_outcome[0], dict)


def test_model_transition_gate_blocks_new_work_until_atomic_activation() -> None:
    old_client = FakeTargetClient()
    service = make_service(old_client)
    old = service.create_conversation("owner-old")

    service.prepare_model_transition()

    with pytest.raises(OperatorError) as create_blocked:
        service.create_conversation("owner-new")
    assert_error(create_blocked, status=409, code="model_transition_in_progress")
    with pytest.raises(OperatorError) as send_blocked:
        service.send_message(
            "owner-old",
            old["id"],
            client_message_id="blocked",
            content="do not cross the gate",
        )
    assert_error(send_blocked, status=409, code="model_transition_in_progress")
    with pytest.raises(OperatorError) as delete_blocked:
        service.delete_conversation("owner-old", old["id"])
    assert_error(delete_blocked, status=409, code="model_transition_in_progress")

    service.retire_conversations_for_model_transition()
    assert old_client.sessions[0].close_calls == 1
    assert service.current_conversation("owner-old") is None

    new_client = FakeTargetClient()
    new_client.manifest = {
        "model_id": "new-model",
        "backend_alias": "vllm",
        "framework": "transformers",
    }
    activated_manifest = copy.deepcopy(new_client.manifest)
    service.activate_model_target(new_client, new_client.manifest)
    new_client.manifest["model_id"] = "mutated-after-activation"

    with pytest.raises(OperatorError) as still_blocked:
        service.create_conversation("owner-new")
    assert_error(still_blocked, status=409, code="model_transition_in_progress")

    service.complete_model_transition()
    new = service.create_conversation("owner-new")

    assert new["id"] == "conversation-two"
    assert new["target_manifest"] == activated_manifest
    assert len(old_client.sessions) == 1
    assert len(new_client.sessions) == 1
    assert new_client.sessions[0].requests == []


def test_pre_retirement_transition_abort_reopens_retained_conversation() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")

    service.prepare_model_transition()
    with pytest.raises(OperatorError) as blocked:
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="blocked-during-preflight",
            content="must wait for observer preflight",
        )
    assert_error(blocked, status=409, code="model_transition_in_progress")

    service.abort_model_transition()
    retained = service.current_conversation("owner-a")
    assert retained is not None
    assert retained["id"] == conversation["id"]
    assert client.sessions[0].close_calls == 0
    assert client.sessions[0].abandon_calls == 0

    service.send_message(
        "owner-a",
        conversation["id"],
        client_message_id="after-preflight-failure",
        content="composer reopened",
    )
    assert len(client.sessions[0].requests) == 1
    assert client.sessions[0].requests[0][0] == "composer reopened"


def test_logout_during_transition_uses_strict_retirement_semantics() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    service.create_conversation("owner-a")
    failed = service.create_conversation("owner-b")
    failed_session = client.sessions[1]
    failed_session.close_error = RuntimeError("private close failure")

    service.prepare_model_transition()
    service.logout("owner-a")
    service.logout("owner-b")

    assert client.sessions[0].close_calls == 1
    assert client.sessions[0].abandon_calls == 0
    assert service.current_conversation("owner-a") is None
    assert failed_session.close_calls == 1
    assert failed_session.abandon_calls == 0
    assert service.current_conversation("owner-b") == {
        **failed,
        "status": "unavailable",
    }
    with pytest.raises(OperatorError) as retire:
        service.retire_conversations_for_model_transition()
    assert_error(retire, status=409, code="conversation_retirement_unsafe")
    assert failed_session.abandon_calls == 0
    service.abort_model_transition()
    assert service.current_conversation("owner-b") is None
    assert failed_session.abandon_calls == 1

    # The logged-out owner's failed close cannot leave an ownerless active
    # conversation blocking all later handoffs.
    service.prepare_model_transition()
    service.retire_conversations_for_model_transition()
    service.abort_model_transition()


def test_logout_of_ambiguous_conversation_is_abandoned_only_after_transition_abort() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")
    session = client.sessions[0]
    session.ambiguous_after_apply_once = True
    with pytest.raises(OperatorError):
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="ambiguous-before-logout",
            content="unknown outcome",
        )

    service.prepare_model_transition()
    service.logout("owner-a")
    assert service.current_conversation("owner-a")["status"] == "unavailable"
    assert session.close_calls == 0
    assert session.abandon_calls == 0

    with pytest.raises(OperatorError) as retire:
        service.retire_conversations_for_model_transition()
    assert_error(retire, status=409, code="conversation_retirement_unsafe")

    service.abort_model_transition()
    assert service.current_conversation("owner-a") is None
    assert session.abandon_calls == 1

    service.prepare_model_transition()
    service.retire_conversations_for_model_transition()
    service.abort_model_transition()
    assert service.create_conversation("owner-b")["id"] == "conversation-two"


def test_unavailable_model_drains_deferred_logged_out_conversation() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    service.create_conversation("owner-a")
    session = client.sessions[0]
    session.close_error = RuntimeError("private close failure")

    service.prepare_model_transition()
    service.logout("owner-a")
    assert service.current_conversation("owner-a")["status"] == "unavailable"
    assert session.abandon_calls == 0

    service.mark_model_unavailable()
    assert service.current_conversation("owner-a") is None
    assert session.abandon_calls == 1
    with pytest.raises(OperatorError) as unavailable:
        service.create_conversation("owner-b")
    assert_error(unavailable, status=503, code="target_unavailable")


def test_strict_model_retirement_failure_is_not_silently_abandoned() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")
    session = client.sessions[0]
    session.close_error = RuntimeError("private close failure")

    service.prepare_model_transition()
    with pytest.raises(OperatorError) as retire:
        service.retire_conversations_for_model_transition()

    assert_error(retire, status=502, code="conversation_retirement_failed")
    assert session.close_calls == 1
    assert session.abandon_calls == 0
    assert service.current_conversation("owner-a")["status"] == "unavailable"
    with pytest.raises(OperatorError) as gated:
        service.create_conversation("owner-b")
    assert_error(gated, status=409, code="model_transition_in_progress")

    service.abort_model_transition()
    with pytest.raises(OperatorError) as unavailable:
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="after-close-failure",
            content="must stay stopped",
        )
    assert_error(unavailable, status=409, code="conversation_unavailable")
    assert session.abandon_calls == 0


def test_ambiguous_conversation_cannot_be_counted_as_strictly_retired() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    conversation = service.create_conversation("owner-a")
    session = client.sessions[0]
    session.ambiguous_after_apply_once = True
    with pytest.raises(OperatorError):
        service.send_message(
            "owner-a",
            conversation["id"],
            client_message_id="ambiguous",
            content="unknown outcome",
        )

    service.prepare_model_transition()
    with pytest.raises(OperatorError) as retire:
        service.retire_conversations_for_model_transition()

    assert_error(retire, status=409, code="conversation_retirement_unsafe")
    assert session.close_calls == 0
    assert session.abandon_calls == 0
    service.mark_model_unavailable()
    with pytest.raises(OperatorError) as unavailable:
        service.create_conversation("owner-b")
    assert_error(unavailable, status=503, code="target_unavailable")


def test_abort_is_rejected_after_binding_swap_and_complete_is_required() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    service.prepare_model_transition()
    service.retire_conversations_for_model_transition()
    replacement = FakeTargetClient()
    replacement.manifest["model_id"] = "replacement"
    service.activate_model_target(replacement, replacement.manifest)

    with pytest.raises(OperatorError) as abort:
        service.abort_model_transition()
    assert_error(abort, status=409, code="model_transition_binding_changed")
    with pytest.raises(OperatorError) as gated:
        service.create_conversation("owner-a")
    assert_error(gated, status=409, code="model_transition_in_progress")

    service.complete_model_transition()
    assert service.create_conversation("owner-a")["target_manifest"]["model_id"] == ("replacement")
    assert client.sessions == []
    assert len(replacement.sessions) == 1


def test_failed_transition_can_abort_before_swap_and_keep_old_binding() -> None:
    client = FakeTargetClient()
    service = make_service(client)
    service.prepare_model_transition()
    service.retire_conversations_for_model_transition()

    service.abort_model_transition()

    created = service.create_conversation("owner-a")
    assert created["target_manifest"] == TARGET_MANIFEST
    assert len(client.sessions) == 1


def test_provenance_is_pinned_per_conversation_and_never_exposes_private_id() -> None:
    old_client = FakeTargetClient()
    service = make_service(old_client)
    first = service.create_conversation("owner-old")
    old_client.sessions[0].next_tool_events = [{"name": "model.inspect", "ok": True}]
    first_response = service.send_message(
        "owner-old",
        first["id"],
        client_message_id="first",
        content="old model",
    )
    first_state = service.current_conversation("owner-old")

    [first_tool] = first_response["tool_events"]
    assert first_tool["target_manifest"] == TARGET_MANIFEST
    assert first_tool["public_correlation"] == CORRELATION_A

    rendered = repr(first_state)
    assert "a" * 64 not in rendered
    assert CORRELATION_A in rendered
    assert first_state["messages"][0]["persistence_state"] == "unconfirmed"
    assert first_state["messages"][0]["attribution_state"] == "public_correlation"


def assert_error(
    exc_info: pytest.ExceptionInfo[OperatorError],
    *,
    status: int,
    code: str,
) -> None:
    assert exc_info.value.status == status
    assert exc_info.value.code == code
