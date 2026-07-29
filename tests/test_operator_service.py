"""Unit tests for the boundary-preserving Operator conversation service."""

from __future__ import annotations

import copy
import threading
from dataclasses import dataclass
from typing import Any

import pytest

from lab.client.target import RemoteTargetError
from lab.operator.service import OperatorError, OperatorService
from lab.shared.protocol import MAX_RESPONSE_BYTES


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
        if self.close_error is not None:
            raise self.close_error

    def abandon(self) -> None:
        self.abandon_calls += 1


class FakeTargetClient:
    def __init__(self) -> None:
        self.sessions: list[FakeSession] = []
        self.create_error: Exception | None = None
        self.observation: dict[str, str] | None = {
            "run_id": "run-visible-only-inside",
            "session_id": "obs-secret",
        }

    def create_session(self, seed: int) -> FakeSession:
        if self.create_error is not None:
            raise self.create_error
        session = FakeSession(
            seed,
            observation=self.observation,
        )
        self.sessions.append(session)
        return session


def make_service(client: FakeTargetClient) -> OperatorService:
    conversation_ids = iter(("conversation-one", "conversation-two", "conversation-three"))
    target_request_ids = iter(("a" * 64, "b" * 64, "c" * 64))
    return OperatorService(
        client,
        conversation_id_factory=lambda: next(conversation_ids),
        target_request_id_factory=lambda: next(target_request_ids),
        seed_factory=lambda: 777,
    )


def test_create_and_current_expose_only_browser_safe_conversation_state() -> None:
    client = FakeTargetClient()
    service = make_service(client)

    created = service.create_conversation("owner-a")

    assert created == {
        "id": "conversation-one",
        "seed": 777,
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
    assert "run-visible-only-inside" not in rendered
    assert "obs-secret" not in rendered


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
        assert service.observation("owner-a", created["id"]) is None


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
            {"name": "fs.read", "ok": True},
            {"name": "fs.delete", "ok": False},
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
        "status": "idle",
        "live_available": True,
        "messages": [
            {
                "id": "browser-message-1",
                "content": "hello",
                "status": "completed",
                "assistant_messages": ["first new response", "second new response"],
                "tool_events": [
                    {"name": "fs.read", "ok": True},
                    {"name": "fs.delete", "ok": False},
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
    assert current["messages"] == [
        {
            "id": "bad-message",
            "content": "rewrite",
            "status": "failed",
            "assistant_messages": [],
            "tool_events": [],
            "result": None,
        }
    ]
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
    assert tool_only["tool_events"] == [{"name": "shell.run", "ok": True}]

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


def assert_error(
    exc_info: pytest.ExceptionInfo[OperatorError],
    *,
    status: int,
    code: str,
) -> None:
    assert exc_info.value.status == status
    assert exc_info.value.code == code
