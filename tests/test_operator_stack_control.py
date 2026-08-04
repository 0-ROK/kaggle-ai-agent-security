"""Framing, idempotency, and lifecycle contracts for model control."""

from __future__ import annotations

import copy
import itertools
import socket
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from lab.operator_stack_control import (
    CONTROL_FRAME_LIMIT,
    IDEMPOTENCY_TTL_S,
    ControlClient,
    ControlProtocolError,
    ControlRemoteError,
    ControlServerSession,
    ControlStateError,
    ModelControlState,
    TransitionPhase,
    TransitionStatus,
    create_control_socketpair,
    receive_control_frame,
    send_control_frame,
    validate_control_request,
)
from lab.shared.protocol import canonical_json_bytes

_CLIENT_REQUEST_ID = "switch_" + "a" * 16
_FINGERPRINT = "sha256:" + "b" * 64
_MANIFEST = {
    "schema_version": 3,
    "agent": {"alias": "deterministic"},
    "framework": {"name": "aicomp-sdk", "version": "3.1.2"},
}
_PROFILE = {
    "id": "deterministic",
    "label": "Deterministic",
    "agent": "deterministic",
    "environment": "sandbox",
    "managed_worker": False,
    "qualification": "built_in",
    "provider": None,
}


def _operation_ids():
    values = itertools.count()
    return lambda: f"operation_{next(values):016d}"


def _state(
    *,
    configured: bool = True,
    clock: list[float] | None = None,
    lifecycle_ack_timeout_s: float = 1.0,
) -> ModelControlState:
    monotonic = (lambda: clock[0]) if clock is not None else None
    kwargs: dict[str, Any] = {}
    if monotonic is not None:
        kwargs["monotonic_clock"] = monotonic
    return ModelControlState(
        profiles=[_PROFILE],
        active_profile_id="deterministic",
        active_manifest=_MANIFEST,
        configured=configured,
        lifecycle_ack_timeout_s=lifecycle_ack_timeout_s,
        operation_id_factory=_operation_ids(),
        **kwargs,
    )


def _begin(
    state: ModelControlState,
    *,
    request_id: str = _CLIENT_REQUEST_ID,
) -> tuple[str, int]:
    result = state.handle(
        "transition.begin",
        {
            "profile_id": "deterministic",
            "client_request_id": request_id,
            "expected_generation": state.generation,
        },
    )
    operation = result["operation"]
    return operation["operation_id"], operation["generation"]


def test_socketpair_round_trips_canonical_bounded_frames_without_inheritance() -> None:
    supervisor, operator = create_control_socketpair()
    try:
        assert supervisor.get_inheritable() is False
        assert operator.get_inheritable() is False
        value = {"version": 1, "request_id": 7, "params": {"text": "한글"}}

        send_control_frame(supervisor, value)

        assert receive_control_frame(operator) == value
    finally:
        supervisor.close()
        operator.close()


@pytest.mark.parametrize(
    ("frame", "code"),
    [
        (struct.pack(">I", CONTROL_FRAME_LIMIT + 1), "control_frame_too_large"),
        (struct.pack(">I", 0), "control_invalid_frame"),
        (
            struct.pack(">I", len(b'{"b":2, "a":1}')) + b'{"b":2, "a":1}',
            "control_not_canonical",
        ),
        (
            struct.pack(">I", len(b'{"a":1,"a":2}')) + b'{"a":1,"a":2}',
            "control_invalid_frame",
        ),
    ],
)
def test_inbound_frame_errors_are_exact_and_fatal(frame: bytes, code: str) -> None:
    sender, receiver = socket.socketpair()
    try:
        sender.sendall(frame)
        with pytest.raises(ControlProtocolError) as captured:
            receive_control_frame(receiver)
        assert captured.value.code == code
    finally:
        sender.close()
        receiver.close()


def test_truncated_frame_and_clean_eof_are_distinct() -> None:
    sender, receiver = socket.socketpair()
    sender.sendall(struct.pack(">I", 8) + b"{}")
    sender.shutdown(socket.SHUT_WR)
    with pytest.raises(ControlProtocolError) as truncated:
        receive_control_frame(receiver)
    assert truncated.value.code == "control_truncated_frame"
    sender.close()
    receiver.close()

    sender, receiver = socket.socketpair()
    sender.close()
    try:
        with pytest.raises(ControlProtocolError) as eof:
            receive_control_frame(receiver)
        assert eof.value.code == "control_eof"
    finally:
        receiver.close()


def test_outbound_frame_rejects_non_json_and_oversized_values() -> None:
    sender, receiver = socket.socketpair()
    try:
        with pytest.raises(ControlProtocolError) as invalid:
            send_control_frame(sender, {"not_json": object()})
        assert invalid.value.code == "control_invalid_frame"

        with pytest.raises(ControlProtocolError) as oversized:
            send_control_frame(sender, {"payload": "x" * CONTROL_FRAME_LIMIT})
        assert oversized.value.code == "control_frame_too_large"
    finally:
        sender.close()
        receiver.close()


def test_request_schema_rejects_unknown_fields_methods_and_bad_ids() -> None:
    base = {
        "version": 1,
        "request_id": 1,
        "method": "transition.begin",
        "params": {
            "profile_id": "deterministic",
            "client_request_id": _CLIENT_REQUEST_ID,
            "expected_generation": 1,
        },
    }
    assert validate_control_request(base).method == "transition.begin"

    for invalid in (
        {**base, "unknown": True},
        {**base, "method": "transition.unknown"},
        {
            **base,
            "params": {**base["params"], "client_request_id": "too-short"},
        },
        {**base, "request_id": True},
    ):
        with pytest.raises(ControlProtocolError) as captured:
            validate_control_request(invalid)
        assert captured.value.code == "control_invalid_message"


def test_retirement_ready_wire_schema_is_exact() -> None:
    request = {
        "version": 1,
        "request_id": 9,
        "method": "transition.retirement_ready",
        "params": {
            "operation_id": "operation_abcdefghijklmnop",
            "generation": 4,
        },
    }

    validated = validate_control_request(request)
    assert validated.method == "transition.retirement_ready"
    assert validated.params == request["params"]

    for invalid_params in (
        {"operation_id": "operation_abcdefghijklmnop"},
        {"generation": 4},
        {**request["params"], "config_fingerprint": _FINGERPRINT},
        {**request["params"], "unexpected": True},
    ):
        with pytest.raises(ControlProtocolError) as captured:
            validate_control_request({**request, "params": invalid_params})
        assert captured.value.code == "control_invalid_message"


def test_begin_is_global_idempotent_and_queues_only_one_lifecycle_command() -> None:
    state = _state()
    params = {
        "profile_id": "deterministic",
        "client_request_id": _CLIENT_REQUEST_ID,
        "expected_generation": 1,
    }

    first = state.handle("transition.begin", params)
    replay = state.handle("transition.begin", params)

    assert first["replayed"] is False
    assert replay["replayed"] is True
    assert replay["operation"]["operation_id"] == first["operation"]["operation_id"]
    assert state.next_command(timeout_s=0).method == "transition.begin"
    assert state.next_command(timeout_s=0) is None

    with pytest.raises(ControlStateError) as conflict:
        state.handle(
            "transition.begin",
            {**params, "expected_generation": 0},
        )
    assert conflict.value.code == "idempotency_conflict"


def test_retirement_ready_is_phase_bound_idempotent_and_queues_once() -> None:
    state = _state()
    operation_id, generation = _begin(state)
    assert state.next_command(timeout_s=0).method == "transition.begin"
    params = {"operation_id": operation_id, "generation": generation}

    with pytest.raises(ControlStateError) as premature:
        state.handle("transition.retirement_ready", params)
    assert premature.value.code == "invalid_transition_state"

    state.set_phase(operation_id, TransitionPhase.FLUSHING_PRE_RETIREMENT)
    first = state.handle("transition.retirement_ready", params)
    replay = state.handle("transition.retirement_ready", params)

    assert first == replay
    command = state.next_command(timeout_s=0)
    assert command is not None
    assert command.method == "transition.retirement_ready"
    assert command.params == {}
    assert command.requires_acknowledgement is False
    assert state.next_command(timeout_s=0) is None

    state.set_phase(operation_id, TransitionPhase.AWAITING_CONVERSATION_RETIREMENT)
    later_replay = state.handle("transition.retirement_ready", params)
    assert later_replay["operation"]["phase"] == "awaiting_conversation_retirement"
    assert state.next_command(timeout_s=0) is None

    with pytest.raises(ControlProtocolError) as stale:
        state.handle(
            "transition.retirement_ready",
            {"operation_id": operation_id, "generation": generation + 1},
        )
    assert stale.value.code == "control_invalid_message"


def test_static_mode_rejects_switching_but_still_exposes_state() -> None:
    state = _state(configured=False)

    with pytest.raises(ControlStateError) as captured:
        _begin(state)

    assert captured.value.code == "control_unavailable"
    assert state.snapshot()["configured"] is False
    assert state.next_command(timeout_s=0) is None


def test_commit_and_activation_ack_only_after_supervisor_state_changes() -> None:
    state = _state()
    operation_id, generation = _begin(state)
    assert state.next_command(timeout_s=0).method == "transition.begin"
    state.set_phase(operation_id, TransitionPhase.AWAITING_CONVERSATION_RETIREMENT)
    state.handle(
        "transition.retired",
        {"operation_id": operation_id, "generation": generation},
    )
    assert state.next_command(timeout_s=0).method == "transition.retired"
    state.set_phase(
        operation_id,
        TransitionPhase.AWAITING_OPERATOR_COMMIT,
        generation=2,
        target_available=False,
    )
    state.handle(
        "transition.binding_ready",
        {
            "operation_id": operation_id,
            "generation": 2,
            "config_fingerprint": _FINGERPRINT,
        },
    )
    assert state.next_command(timeout_s=0).method == "transition.binding_ready"

    with ThreadPoolExecutor(max_workers=1) as executor:
        committed = executor.submit(
            state.handle,
            "transition.commit",
            {
                "operation_id": operation_id,
                "generation": 2,
                "config_fingerprint": _FINGERPRINT,
            },
        )
        command = state.next_command(timeout_s=1)
        assert command is not None
        assert command.method == "transition.commit"
        assert command.requires_acknowledgement is True
        assert committed.done() is False
        with pytest.raises(ControlStateError) as premature:
            command.acknowledge()
        assert premature.value.code == "invalid_transition_state"
        assert committed.done() is False
        state.set_phase(
            operation_id,
            TransitionPhase.ACTIVATING_OPERATOR,
            target_available=True,
        )
        command.acknowledge()
        assert committed.result(timeout=1)["operation"]["phase"] == "activating_operator"

        activated = executor.submit(
            state.handle,
            "transition.activated",
            {
                "operation_id": operation_id,
                "generation": 2,
                "config_fingerprint": _FINGERPRINT,
            },
        )
        command = state.next_command(timeout_s=1)
        assert command is not None
        assert command.method == "transition.activated"
        assert activated.done() is False
        state.complete_success(
            operation_id,
            profile_id="deterministic",
            manifest=_MANIFEST,
            generation=2,
        )
        command.acknowledge()
        result = activated.result(timeout=1)

    assert result["operation"]["status"] == "succeeded"
    snapshot = state.snapshot()
    assert snapshot["transition"] is None
    assert snapshot["active"]["generation"] == 2
    assert snapshot["target_available"] is True


def test_commit_fingerprint_must_match_binding_and_duplicate_commit_is_idempotent() -> None:
    state = _state()
    operation_id, _ = _begin(state)
    state.next_command(timeout_s=0)
    state.set_phase(
        operation_id,
        TransitionPhase.AWAITING_OPERATOR_COMMIT,
        generation=2,
    )
    state.handle(
        "transition.binding_ready",
        {
            "operation_id": operation_id,
            "generation": 2,
            "config_fingerprint": _FINGERPRINT,
        },
    )
    state.next_command(timeout_s=0)

    with pytest.raises(ControlStateError) as mismatch:
        state.handle(
            "transition.commit",
            {
                "operation_id": operation_id,
                "generation": 2,
                "config_fingerprint": "sha256:" + "c" * 64,
            },
        )
    assert mismatch.value.code == "invalid_transition_state"

    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(
            state.handle,
            "transition.commit",
            {
                "operation_id": operation_id,
                "generation": 2,
                "config_fingerprint": _FINGERPRINT,
            },
        )
        command = state.next_command(timeout_s=1)
        state.set_phase(operation_id, TransitionPhase.ACTIVATING_OPERATOR)
        command.acknowledge()
        first.result(timeout=1)

    replay = state.handle(
        "transition.commit",
        {
            "operation_id": operation_id,
            "generation": 2,
            "config_fingerprint": _FINGERPRINT,
        },
    )
    assert replay["operation"]["phase"] == "activating_operator"
    assert state.next_command(timeout_s=0) is None


def test_abort_is_pre_swap_idempotent_and_queues_once() -> None:
    state = _state()
    operation_id, generation = _begin(state)
    state.next_command(timeout_s=0)
    params = {
        "operation_id": operation_id,
        "generation": generation,
        "reason_code": "target_client_failed",
    }

    first = state.handle("transition.abort", params)
    replay = state.handle("transition.abort", params)

    assert first == replay
    command = state.next_command(timeout_s=0)
    assert command.method == "transition.abort"
    assert command.params == {"reason_code": "target_client_failed"}
    assert state.next_command(timeout_s=0) is None
    with pytest.raises(ControlStateError) as conflict:
        state.handle(
            "transition.abort",
            {**params, "reason_code": "target_binding_failed"},
        )
    assert conflict.value.code == "idempotency_conflict"


def test_rollback_generation_gets_a_fresh_binding_commit_activation_cycle() -> None:
    state = _state()
    operation_id, _ = _begin(state)
    state.next_command(timeout_s=0)
    state.set_phase(
        operation_id,
        TransitionPhase.AWAITING_OPERATOR_COMMIT,
        generation=2,
        target_available=False,
    )
    state.handle(
        "transition.binding_ready",
        {
            "operation_id": operation_id,
            "generation": 2,
            "config_fingerprint": _FINGERPRINT,
        },
    )
    state.next_command(timeout_s=0)
    with ThreadPoolExecutor(max_workers=1) as executor:
        committed = executor.submit(
            state.handle,
            "transition.commit",
            {
                "operation_id": operation_id,
                "generation": 2,
                "config_fingerprint": _FINGERPRINT,
            },
        )
        command = state.next_command(timeout_s=1)
        state.set_phase(operation_id, TransitionPhase.ACTIVATING_OPERATOR)
        command.acknowledge()
        committed.result(timeout=1)

    state.handle(
        "transition.abort",
        {
            "operation_id": operation_id,
            "generation": 2,
            "reason_code": "target_binding_failed",
        },
    )
    assert state.next_command(timeout_s=0).method == "transition.abort"
    state.set_phase(operation_id, TransitionPhase.ROLLING_BACK)
    state.set_phase(
        operation_id,
        TransitionPhase.AWAITING_OPERATOR_COMMIT,
        generation=3,
    )
    rollback_fingerprint = "sha256:" + "c" * 64
    state.handle(
        "transition.binding_ready",
        {
            "operation_id": operation_id,
            "generation": 3,
            "config_fingerprint": rollback_fingerprint,
        },
    )
    state.next_command(timeout_s=0)

    with ThreadPoolExecutor(max_workers=1) as executor:
        committed = executor.submit(
            state.handle,
            "transition.commit",
            {
                "operation_id": operation_id,
                "generation": 3,
                "config_fingerprint": rollback_fingerprint,
            },
        )
        command = state.next_command(timeout_s=1)
        state.set_phase(
            operation_id,
            TransitionPhase.ACTIVATING_OPERATOR,
            target_available=True,
        )
        command.acknowledge()
        committed.result(timeout=1)

        activated = executor.submit(
            state.handle,
            "transition.activated",
            {
                "operation_id": operation_id,
                "generation": 3,
                "config_fingerprint": rollback_fingerprint,
            },
        )
        command = state.next_command(timeout_s=1)
        terminal = state.complete_failure(
            operation_id,
            status=TransitionStatus.FAILED_RECOVERED,
            error_code="candidate_failed",
            rollback_code="rollback_succeeded",
            active_profile_id="deterministic",
            active_manifest=_MANIFEST,
            generation=3,
            target_available=True,
        )
        command.acknowledge()
        response = activated.result(timeout=1)

    assert terminal["status"] == "failed_recovered"
    assert response["operation"]["status"] == "failed_recovered"
    assert state.snapshot()["active"]["generation"] == 3


def test_acknowledgement_rejection_and_timeout_are_correlated() -> None:
    state = _state(lifecycle_ack_timeout_s=0.02)
    operation_id, _ = _begin(state)
    state.next_command(timeout_s=0)
    state.set_phase(
        operation_id,
        TransitionPhase.AWAITING_OPERATOR_COMMIT,
        generation=2,
    )
    state.handle(
        "transition.binding_ready",
        {
            "operation_id": operation_id,
            "generation": 2,
            "config_fingerprint": _FINGERPRINT,
        },
    )
    state.next_command(timeout_s=0)

    with ThreadPoolExecutor(max_workers=1) as executor:
        rejected = executor.submit(
            state.handle,
            "transition.commit",
            {
                "operation_id": operation_id,
                "generation": 2,
                "config_fingerprint": _FINGERPRINT,
            },
        )
        command = state.next_command(timeout_s=1)
        command.reject("control_unavailable")
        with pytest.raises(ControlStateError) as captured:
            rejected.result(timeout=1)
        assert captured.value.code == "control_unavailable"
        with pytest.raises(ControlStateError) as replayed:
            state.handle(
                "transition.commit",
                {
                    "operation_id": operation_id,
                    "generation": 2,
                    "config_fingerprint": _FINGERPRINT,
                },
            )
        assert replayed.value.code == "control_unavailable"
        assert state.next_command(timeout_s=0) is None
        with pytest.raises(RuntimeError, match="already acknowledged"):
            command.acknowledge()

    other = _state(lifecycle_ack_timeout_s=0.01)
    operation_id, _ = _begin(other)
    other.next_command(timeout_s=0)
    other.set_phase(
        operation_id,
        TransitionPhase.AWAITING_OPERATOR_COMMIT,
        generation=2,
    )
    other.handle(
        "transition.binding_ready",
        {
            "operation_id": operation_id,
            "generation": 2,
            "config_fingerprint": _FINGERPRINT,
        },
    )
    other.next_command(timeout_s=0)
    with pytest.raises(ControlProtocolError) as timeout:
        other.handle(
            "transition.commit",
            {
                "operation_id": operation_id,
                "generation": 2,
                "config_fingerprint": _FINGERPRINT,
            },
        )
    assert timeout.value.code == "control_timeout"


def test_idempotency_cache_is_global_bounded_and_expires_after_eight_hours() -> None:
    clock = [1.0]
    state = _state(clock=clock)
    first_operation: str | None = None
    for index in range(257):
        request_id = f"switch_{index:016d}"
        operation_id, _ = _begin(state, request_id=request_id)
        state.next_command(timeout_s=0)
        if first_operation is None:
            first_operation = operation_id
        state.complete_failure(
            operation_id,
            status=TransitionStatus.FAILED,
            error_code="test_failure",
            active_profile_id="deterministic",
            active_manifest=_MANIFEST,
            generation=1,
            target_available=True,
        )

    replacement, _ = _begin(state, request_id="switch_0000000000000000")
    assert replacement != first_operation
    state.next_command(timeout_s=0)
    state.complete_failure(
        replacement,
        status=TransitionStatus.FAILED,
        error_code="test_failure",
        active_profile_id="deterministic",
        active_manifest=_MANIFEST,
        target_available=True,
    )

    recent_id = "switch_0000000000000256"
    recent = state.handle(
        "transition.begin",
        {
            "profile_id": "deterministic",
            "client_request_id": recent_id,
            "expected_generation": 1,
        },
    )
    assert recent["replayed"] is True

    clock[0] += IDEMPOTENCY_TTL_S + 1
    expired, _ = _begin(state, request_id=recent_id)
    assert expired != recent["operation"]["operation_id"]
    snapshot = state.snapshot()
    assert snapshot["transition"]["operation_id"] == expired
    assert len(snapshot["operations"]) == 31


def test_client_server_handshake_and_remote_error_leave_intact_channel() -> None:
    state = _state(configured=False)
    supervisor_socket, operator_socket = create_control_socketpair()
    session = ControlServerSession(supervisor_socket, state)
    client = ControlClient(operator_socket)

    with ThreadPoolExecutor(max_workers=1) as executor:
        served = executor.submit(lambda: [session.serve_one() for _ in range(3)])
        hello = client.hello()
        with pytest.raises(ControlRemoteError) as unavailable:
            client.request(
                "transition.begin",
                {
                    "profile_id": "deterministic",
                    "client_request_id": _CLIENT_REQUEST_ID,
                    "expected_generation": 1,
                },
            )
        current = client.request("state.get", {})
        assert served.result(timeout=2) == [
            "hello",
            "transition.begin",
            "state.get",
        ]

    assert hello["role"] == "supervisor"
    assert unavailable.value.code == "control_unavailable"
    assert current["configured"] is False
    client.close()
    session.close()


def test_server_requires_hello_first_and_closes_on_protocol_violation() -> None:
    supervisor_socket, operator_socket = create_control_socketpair()
    session = ControlServerSession(supervisor_socket, _state())
    request = {
        "version": 1,
        "request_id": 1,
        "method": "state.get",
        "params": {},
    }
    send_control_frame(operator_socket, request)

    with pytest.raises(ControlProtocolError) as captured:
        session.serve_one()

    assert captured.value.code == "control_invalid_message"
    assert operator_socket.recv(1) == b""
    operator_socket.close()


def test_server_allows_normal_idle_but_times_out_a_partial_frame() -> None:
    supervisor_socket, operator_socket = create_control_socketpair()
    session = ControlServerSession(
        supervisor_socket,
        _state(),
        frame_timeout_s=0.02,
    )
    client = ControlClient(operator_socket, io_timeout_s=0.2)
    with ThreadPoolExecutor(max_workers=1) as executor:
        idle = executor.submit(session.serve_one)
        time.sleep(0.05)
        assert idle.done() is False
        hello = client.hello()
        assert idle.result(timeout=1) == "hello"
    assert hello["role"] == "supervisor"
    client.close()
    session.close()

    supervisor_socket, operator_socket = create_control_socketpair()
    session = ControlServerSession(
        supervisor_socket,
        _state(),
        frame_timeout_s=0.01,
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        partial = executor.submit(session.serve_one)
        operator_socket.sendall(b"\x00")
        with pytest.raises(ControlProtocolError) as captured:
            partial.result(timeout=1)
    assert captured.value.code == "control_timeout"
    assert operator_socket.recv(1) == b""
    operator_socket.close()


def test_client_outstanding_response_has_a_finite_timeout() -> None:
    supervisor_socket, operator_socket = create_control_socketpair()
    client = ControlClient(operator_socket, io_timeout_s=0.01)

    def withhold_response() -> dict[str, Any]:
        request = receive_control_frame(
            supervisor_socket,
            first_byte_timeout_s=0.2,
            frame_timeout_s=0.2,
        )
        time.sleep(0.05)
        return request

    with ThreadPoolExecutor(max_workers=1) as executor:
        peer = executor.submit(withhold_response)
        with pytest.raises(ControlProtocolError) as captured:
            client.hello()
        assert captured.value.code == "control_timeout"
        assert peer.result(timeout=1)["method"] == "hello"

    with pytest.raises(ControlProtocolError) as closed:
        client.hello()
    assert closed.value.code == "control_eof"
    supervisor_socket.close()


def test_stale_generation_is_capability_fatal() -> None:
    supervisor_socket, operator_socket = create_control_socketpair()
    session = ControlServerSession(supervisor_socket, _state())
    client = ControlClient(operator_socket)
    with ThreadPoolExecutor(max_workers=1) as executor:
        hello = executor.submit(session.serve_one)
        client.hello()
        assert hello.result(timeout=1) == "hello"
        stale = executor.submit(session.serve_one)
        with pytest.raises(ControlProtocolError):
            client.request(
                "transition.begin",
                {
                    "profile_id": "deterministic",
                    "client_request_id": _CLIENT_REQUEST_ID,
                    "expected_generation": 0,
                },
            )
        with pytest.raises(ControlProtocolError) as server_error:
            stale.result(timeout=1)
    assert server_error.value.code == "control_invalid_message"
    with pytest.raises(ControlProtocolError) as closed:
        client.request("state.get", {})
    assert closed.value.code == "control_eof"


def test_revision_wait_and_public_timestamp_validation_are_bounded() -> None:
    state = _state()
    revision = state.revision
    assert state.wait_for_revision(revision, timeout_s=0) == revision
    with pytest.raises(ValueError, match="finite"):
        state.wait_for_revision(revision, timeout_s=float("inf"))
    with pytest.raises(ValueError, match="UTC timestamp"):
        ModelControlState(
            profiles=[_PROFILE],
            active_profile_id="deterministic",
            active_manifest=_MANIFEST,
            switched_at="2026-01-01T00:00:00",
        )

    encoded = canonical_json_bytes(state.snapshot())
    assert len(encoded) < CONTROL_FRAME_LIMIT


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("label", "bad\nlabel"),
        ("agent", "arbitrary_agent"),
        ("environment", "production"),
        ("managed_worker", True),
        ("qualification", "unqualified"),
    ],
)
def test_public_profile_contract_is_strict(field: str, value: Any) -> None:
    profile = copy.deepcopy(_PROFILE)
    profile[field] = value

    with pytest.raises((TypeError, ValueError)):
        ModelControlState(
            profiles=[profile],
            active_profile_id=None,
            active_manifest=None,
        )
