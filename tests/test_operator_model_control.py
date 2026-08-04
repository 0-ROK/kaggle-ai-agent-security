"""Focused tests for the Operator-side model-transition coordinator."""

from __future__ import annotations

import copy
import threading
import time
from collections.abc import Callable
from typing import Any
from unittest.mock import Mock, call

import pytest

from lab.client.target import RemoteTargetClient
from lab.operator.model_control import ModelTransitionController
from lab.operator.service import OperatorError, OperatorService
from lab.operator_stack_control import (
    ControlClient,
    ControlProtocolError,
    ControlRemoteError,
)

_OLD_FINGERPRINT = f"sha256:{'1' * 64}"
_NEW_FINGERPRINT = f"sha256:{'2' * 64}"
_OPERATION_ID = "operation_abcdefghijklmnop"
_REQUEST_ID = "switch_abcdefghijklmnop"


def _operation(
    *,
    status: str = "running",
    phase: str = "quiescing",
    profile: str = "new",
    generation: int = 4,
) -> dict[str, Any]:
    return {
        "operation_id": _OPERATION_ID,
        "client_request_id": _REQUEST_ID,
        "from_profile_id": "old",
        "to_profile_id": profile,
        "generation": generation,
        "status": status,
        "phase": phase,
        "requested_at": "2026-07-30T00:00:00.000+00:00",
        "updated_at": "2026-07-30T00:00:01.000+00:00",
        "completed_at": ("2026-07-30T00:00:02.000+00:00" if status != "running" else None),
        "elapsed_ms": 1000,
        "stage_history": [],
        "error_code": None,
        "rollback_code": None,
        "target_available": status != "failed_unavailable",
    }


def _state(
    *,
    transition: dict[str, Any] | None = None,
    active_profile: str = "old",
    manifest: dict[str, Any] | None = None,
    target_available: bool = True,
) -> dict[str, Any]:
    active_manifest = {"config_fingerprint": _OLD_FINGERPRINT} if manifest is None else manifest
    return {
        "configured": True,
        "profiles": [
            {
                "id": "old",
                "label": "Old",
                "agent": "deterministic",
                "environment": "sandbox",
                "managed_worker": False,
                "qualification": "built_in",
                "provider": None,
            },
            {
                "id": "new",
                "label": "New",
                "agent": "gpt_oss_vllm",
                "environment": "sandbox",
                "managed_worker": True,
                "qualification": "fidelity",
                "provider": {"framework": "vllm"},
            },
        ],
        "active": (
            {
                "profile_id": active_profile,
                "manifest": copy.deepcopy(active_manifest),
                "generation": 4,
                "switched_at": "2026-07-30T00:00:00.000+00:00",
            }
            if target_available
            else None
        ),
        "transition": copy.deepcopy(transition),
        "operations": [] if transition is None else [copy.deepcopy(transition)],
        "target_available": target_available,
        "revision": 1,
    }


def _target(
    fingerprint: str,
    *,
    flush: Callable[..., int] | None = None,
) -> Mock:
    target = Mock(spec=RemoteTargetClient)
    target.base_url = "http://127.0.0.1:8766"
    target.config_fingerprint = fingerprint
    target.manifest = {
        "config_fingerprint": fingerprint,
        "backend_alias": "deterministic_rules" if fingerprint == _OLD_FINGERPRINT else "vllm",
    }
    target.flush_telemetry.side_effect = flush
    target.flush_telemetry.return_value = 12
    return target


def _service() -> Mock:
    return Mock(spec=OperatorService)


def _control(handler: Callable[[str, dict[str, Any]], dict[str, Any]]) -> Mock:
    control = Mock(spec=ControlClient)
    control.hello.return_value = {"state": _state()}
    control.request.side_effect = handler
    return control


def _wait_until(predicate: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 2
    while not predicate():
        if time.monotonic() >= deadline:
            pytest.fail("background model coordinator did not settle")
        time.sleep(0.005)


def test_success_waits_for_commit_ack_before_atomic_service_activation() -> None:
    events: list[str] = []
    service = _service()
    service.retire_conversations_for_model_transition.side_effect = lambda: events.append("retire")
    service.activate_model_target.side_effect = lambda *_: events.append("activate")
    service.complete_model_transition.side_effect = lambda: events.append("complete")
    current = _target(_OLD_FINGERPRINT)
    staged = _target(_NEW_FINGERPRINT)
    retirement_ready = False
    retired = False

    def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal retirement_ready, retired
        events.append(method)
        if method == "transition.begin":
            return {"operation": _operation(), "replayed": False}
        if method == "transition.retirement_ready":
            retirement_ready = True
            return {"operation": _operation(phase="flushing_pre_retirement")}
        if method == "transition.retired":
            retired = True
            return {"operation": _operation(phase="flushing_post_retirement")}
        if method == "state.get":
            if not retirement_ready:
                return _state(transition=_operation(phase="flushing_pre_retirement"))
            if not retired:
                return _state(transition=_operation(phase="awaiting_conversation_retirement"))
            awaiting = _operation(
                phase="awaiting_operator_commit",
                generation=5,
            )
            return _state(transition=awaiting)
        if method == "transition.commit":
            assert params["generation"] == 5
            return {
                "operation": _operation(
                    phase="activating_operator",
                    generation=5,
                )
            }
        if method == "transition.activated":
            assert params["generation"] == 5
            return {
                "operation": _operation(
                    status="succeeded",
                    phase="ready",
                    generation=5,
                ),
            }
        return {
            "operation": _operation(
                phase="awaiting_operator_commit",
                generation=5,
            )
        }

    controller = ModelTransitionController(
        service,
        _control(request),
        current,
        lambda: staged,
        poll_interval_s=0,
    )
    accepted = controller.request_transition("new", _REQUEST_ID, True)
    assert accepted["replayed"] is False
    _wait_until(lambda: service.complete_model_transition.called)

    assert events.index("transition.retirement_ready") < events.index("retire")
    assert events.index("retire") < events.index("transition.retired")
    assert events.index("transition.commit") < events.index("activate")
    assert events.index("activate") < events.index("transition.activated")
    assert events.index("transition.activated") < events.index("complete")
    assert current.flush_telemetry.call_count == 2
    service.retire_conversations_for_model_transition.assert_called_once_with()
    service.activate_model_target.assert_called_once_with(staged, staged.manifest)
    current.close.assert_called_once()
    replay = controller.request_transition("new", _REQUEST_ID, True)
    assert replay["replayed"] is True
    assert replay["operation"]["status"] == "succeeded"
    controller.close()


def test_busy_request_is_rejected_and_same_request_is_replayed_once() -> None:
    entered = threading.Event()
    release = threading.Event()

    def blocking_flush(**_: Any) -> int:
        entered.set()
        assert release.wait(2)
        raise RuntimeError("synthetic pre-retirement failure")

    current = _target(_OLD_FINGERPRINT, flush=blocking_flush)
    service = _service()

    def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        del params
        if method == "transition.begin":
            return {"operation": _operation(), "replayed": False}
        if method == "state.get":
            return _state(transition=_operation(phase="flushing_pre_retirement"))
        return {"operation": _operation(phase="aborting")}

    control = _control(request)
    controller = ModelTransitionController(service, control, current, lambda: current)
    controller.request_transition("new", _REQUEST_ID, True)
    assert entered.wait(1)

    replayed = controller.request_transition("new", _REQUEST_ID, True)
    assert replayed["replayed"] is True
    with pytest.raises(OperatorError) as captured:
        controller.request_transition("new", "switch_ponmlkjihgfedcba", True)
    assert (captured.value.status, captured.value.code) == (
        409,
        "model_transition_in_progress",
    )
    assert (
        control.request.call_args_list.count(
            call(
                "transition.begin",
                {
                    "profile_id": "new",
                    "client_request_id": _REQUEST_ID,
                    "expected_generation": 4,
                },
            )
        )
        == 1
    )
    release.set()
    _wait_until(lambda: service.abort_model_transition.called)
    controller.close()


@pytest.mark.parametrize(
    ("profile", "request_id", "confirmed", "status", "code"),
    [
        ("missing", _REQUEST_ID, True, 400, "unknown_profile"),
        ("new", _REQUEST_ID, False, 409, "model_transition_confirmation_required"),
        ("INVALID", _REQUEST_ID, True, 400, "invalid_profile_id"),
        ("new", "short", True, 400, "invalid_client_request_id"),
    ],
)
def test_invalid_or_unconfirmed_requests_never_acquire_service_gate(
    profile: str,
    request_id: str,
    confirmed: bool,
    status: int,
    code: str,
) -> None:
    service = _service()
    controller = ModelTransitionController(
        service,
        _control(lambda *_: pytest.fail("control request was not expected")),
        _target(_OLD_FINGERPRINT),
        lambda: _target(_NEW_FINGERPRINT),
    )
    with pytest.raises(OperatorError) as captured:
        controller.request_transition(profile, request_id, confirmed)
    assert (captured.value.status, captured.value.code) == (status, code)
    service.prepare_model_transition.assert_not_called()
    controller.close()


def test_safe_remote_begin_error_releases_gate_and_maps_to_public_status() -> None:
    service = _service()

    def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        del params
        if method == "transition.begin":
            raise ControlRemoteError(
                "transition_conflict",
                "another model transition is already in progress",
            )
        return _state()

    controller = ModelTransitionController(
        service,
        _control(request),
        _target(_OLD_FINGERPRINT),
        lambda: _target(_NEW_FINGERPRINT),
    )
    with pytest.raises(OperatorError) as captured:
        controller.request_transition("new", _REQUEST_ID, True)
    assert (captured.value.status, captured.value.code) == (
        409,
        "transition_conflict",
    )
    service.abort_model_transition.assert_called_once_with()
    controller.close()


def test_snapshot_and_transition_begin_do_not_invert_controller_and_wire_locks() -> None:
    service = _service()
    current = _target(
        _OLD_FINGERPRINT,
        flush=lambda **_: (_ for _ in ()).throw(OSError()),
    )
    wire_lock = threading.Lock()
    snapshot_entered = threading.Event()
    release_snapshot = threading.Event()
    first_snapshot = True

    def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal first_snapshot
        del params
        with wire_lock:
            if method == "state.get" and first_snapshot:
                first_snapshot = False
                snapshot_entered.set()
                assert release_snapshot.wait(2)
                return _state()
            if method == "transition.begin":
                return {"operation": _operation(), "replayed": False}
            if method == "state.get":
                return _state(transition=_operation(phase="flushing_pre_retirement"))
            return {"operation": _operation(phase="aborting")}

    controller = ModelTransitionController(
        service,
        _control(request),
        current,
        lambda: _target(_NEW_FINGERPRINT),
    )
    snapshot_thread = threading.Thread(target=controller.snapshot)
    result: list[dict[str, Any]] = []
    transition_thread = threading.Thread(
        target=lambda: result.append(controller.request_transition("new", _REQUEST_ID, True))
    )
    snapshot_thread.start()
    assert snapshot_entered.wait(1)
    transition_thread.start()
    release_snapshot.set()
    snapshot_thread.join(1)
    transition_thread.join(1)
    assert not snapshot_thread.is_alive()
    assert not transition_thread.is_alive()
    assert result[0]["operation"]["operation_id"] == _OPERATION_ID
    _wait_until(lambda: service.abort_model_transition.called)
    controller.close()


def test_failure_before_retirement_aborts_control_then_reopens_service() -> None:
    service = _service()
    current = _target(_OLD_FINGERPRINT, flush=lambda **_: (_ for _ in ()).throw(OSError()))
    methods: list[str] = []

    def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        del params
        methods.append(method)
        if method == "transition.begin":
            return {"operation": _operation(), "replayed": False}
        if method == "state.get":
            return _state(transition=_operation(phase="flushing_pre_retirement"))
        return {"operation": _operation(phase="aborting")}

    controller = ModelTransitionController(
        service,
        _control(request),
        current,
        lambda: _target(_NEW_FINGERPRINT),
    )
    controller.request_transition("new", _REQUEST_ID, True)
    _wait_until(lambda: service.abort_model_transition.called)
    assert "transition.abort" in methods
    assert "transition.retirement_ready" not in methods
    service.retire_conversations_for_model_transition.assert_not_called()
    service.mark_model_unavailable.assert_not_called()
    controller.close()


def test_terminal_available_failure_retains_current_target_and_releases_gate() -> None:
    events: list[str] = []
    service = _service()
    service.abort_model_transition.side_effect = lambda: events.append("abort_service_gate")
    current = _target(_OLD_FINGERPRINT)
    factory = Mock(side_effect=AssertionError("no replacement client should be created"))

    terminal = _operation(
        status="failed",
        phase="ready",
        generation=4,
    )
    terminal["error_code"] = "observer_unavailable"
    failed_state = _state(transition=None, manifest=current.manifest)
    failed_state["operations"] = [copy.deepcopy(terminal)]
    retirement_ready = False

    def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal retirement_ready
        del params
        events.append(method)
        if method == "transition.begin":
            return {"operation": _operation(), "replayed": False}
        if method == "transition.retirement_ready":
            retirement_ready = True
            return {
                "operation": _operation(
                    phase="flushing_pre_retirement",
                )
            }
        if method == "state.get":
            if not retirement_ready:
                return _state(transition=_operation(phase="flushing_pre_retirement"))
            return copy.deepcopy(failed_state)
        if method == "transition.abort":
            pytest.fail("a terminal supervisor operation must not be aborted again")
        pytest.fail(f"unexpected control method: {method}")

    control = _control(request)
    controller = ModelTransitionController(
        service,
        control,
        current,
        factory,
        poll_interval_s=0,
    )
    controller.request_transition("new", _REQUEST_ID, True)
    _wait_until(lambda: service.abort_model_transition.called)

    service.retire_conversations_for_model_transition.assert_not_called()
    service.abort_model_transition.assert_called_once_with()
    service.activate_model_target.assert_not_called()
    service.complete_model_transition.assert_not_called()
    service.mark_model_unavailable.assert_not_called()
    assert events.index("transition.retirement_ready") < events.index("abort_service_gate")
    assert "transition.retired" not in events
    assert "transition.abort" not in events
    factory.assert_not_called()
    current.close.assert_not_called()
    control.close.assert_not_called()
    snapshot = controller.snapshot()
    assert snapshot["target_available"] is True
    assert snapshot["active"]["profile_id"] == "old"
    assert snapshot["active"]["generation"] == 4
    assert snapshot["active"]["manifest"] == current.manifest
    assert snapshot["operations"][0]["status"] == "failed"
    replay = controller.request_transition("new", _REQUEST_ID, True)
    assert replay["replayed"] is True
    assert replay["operation"]["status"] == "failed"

    controller.close()
    current.close.assert_called_once_with(timeout_s=2.0)


def test_failure_after_retirement_waits_for_rollback_and_rebinds_fresh_client() -> None:
    service = _service()
    current = _target(_OLD_FINGERPRINT)
    recovered = _target(_OLD_FINGERPRINT)
    methods: list[str] = []
    retirement_ready = False
    retired = False
    abort_seen = False
    activated_seen = False

    def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal abort_seen, activated_seen, retirement_ready, retired
        methods.append(method)
        if method == "transition.begin":
            return {"operation": _operation(), "replayed": False}
        if method == "transition.retirement_ready":
            retirement_ready = True
            return {"operation": _operation(phase="flushing_pre_retirement")}
        if method == "transition.retired":
            retired = True
            return {"operation": _operation(phase="flushing_post_retirement")}
        if method == "transition.abort":
            abort_seen = True
            return {"operation": _operation(phase="aborting")}
        if method == "state.get" and not abort_seen:
            if not retirement_ready:
                return _state(transition=_operation(phase="flushing_pre_retirement"))
            if not retired:
                return _state(transition=_operation(phase="awaiting_conversation_retirement"))
            return _state(transition=_operation(phase="awaiting_operator_commit"))
        if method == "state.get" and not activated_seen:
            rollback = _operation(
                phase="awaiting_operator_commit",
                generation=5,
            )
            return _state(transition=rollback)
        if method == "transition.commit":
            assert params["generation"] == 5
            return {
                "operation": _operation(
                    phase="activating_operator",
                    generation=5,
                )
            }
        if method == "transition.activated":
            assert params["generation"] == 5
            activated_seen = True
            return {
                "operation": _operation(
                    status="failed_recovered",
                    phase="ready",
                    generation=5,
                )
            }
        if method == "state.get":
            terminal = _operation(
                status="failed_recovered",
                phase="ready",
                generation=5,
            )
            recovered_state = _state(transition=None, manifest=current.manifest)
            recovered_state["active"]["generation"] = 5
            return recovered_state | {
                "operations": [terminal],
            }
        return {
            "operation": _operation(
                phase="awaiting_operator_commit",
                generation=5,
            )
        }

    factories = iter(
        [
            RuntimeError("new client handshake failed"),
            recovered,
        ]
    )

    def factory() -> RemoteTargetClient:
        value = next(factories)
        if isinstance(value, Exception):
            raise value
        return value

    controller = ModelTransitionController(
        service,
        _control(request),
        current,
        factory,
        poll_interval_s=0,
    )
    controller.request_transition("new", _REQUEST_ID, True)
    _wait_until(lambda: service.complete_model_transition.called)
    assert "transition.abort" in methods
    service.activate_model_target.assert_called_once_with(recovered, recovered.manifest)
    service.mark_model_unavailable.assert_not_called()
    controller.close()


def test_supervisor_started_rollback_rebinds_recovered_target_without_aborting() -> None:
    events: list[str] = []
    service = _service()
    service.activate_model_target.side_effect = lambda *_: events.append("activate")
    service.complete_model_transition.side_effect = lambda: events.append("complete")
    current = _target(_OLD_FINGERPRINT)
    current.close.side_effect = lambda **_: events.append("close_previous")
    recovered = _target(_OLD_FINGERPRINT)
    factory = Mock(return_value=recovered)
    retirement_ready = False
    retired = False
    activated_seen = False

    rollback = _operation(
        phase="awaiting_operator_commit",
        generation=6,
    )
    rollback["error_code"] = "worker_start_failed"
    rollback["target_available"] = False
    rollback["stage_history"] = [
        {
            "phase": "rolling_back",
            "started_at": "2026-07-30T00:00:01.000+00:00",
            "ended_at": "2026-07-30T00:00:02.000+00:00",
            "duration_ms": 1000,
        },
        {
            "phase": "awaiting_operator_commit",
            "started_at": "2026-07-30T00:00:02.000+00:00",
            "ended_at": None,
            "duration_ms": 0,
        },
    ]
    terminal = copy.deepcopy(rollback)
    terminal.update(
        {
            "status": "failed_recovered",
            "phase": "ready",
            "completed_at": "2026-07-30T00:00:03.000+00:00",
            "rollback_code": "previous_profile_restarted",
            "target_available": True,
        }
    )

    def recovered_state() -> dict[str, Any]:
        state = _state(transition=None, manifest=recovered.manifest)
        state["active"]["generation"] = 6
        state["operations"] = [copy.deepcopy(terminal)]
        return state

    def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal activated_seen, retirement_ready, retired
        events.append(method)
        if method == "transition.begin":
            return {"operation": _operation(), "replayed": False}
        if method == "transition.retirement_ready":
            retirement_ready = True
            return {"operation": _operation(phase="flushing_pre_retirement")}
        if method == "transition.retired":
            retired = True
            return {
                "operation": _operation(
                    phase="flushing_post_retirement",
                )
            }
        if method == "state.get":
            if not retirement_ready:
                return _state(transition=_operation(phase="flushing_pre_retirement"))
            if not retired:
                return _state(transition=_operation(phase="awaiting_conversation_retirement"))
            return recovered_state() if activated_seen else _state(transition=rollback)
        if method == "transition.binding_ready":
            assert params["generation"] == 6
            assert params["config_fingerprint"] == _OLD_FINGERPRINT
            return {"operation": copy.deepcopy(rollback)}
        if method == "transition.commit":
            assert params["generation"] == 6
            assert params["config_fingerprint"] == _OLD_FINGERPRINT
            committed = copy.deepcopy(rollback)
            committed["phase"] = "activating_operator"
            return {"operation": committed}
        if method == "transition.activated":
            assert params["generation"] == 6
            assert params["config_fingerprint"] == _OLD_FINGERPRINT
            assert service.activate_model_target.called
            activated_seen = True
            return {"operation": copy.deepcopy(terminal)}
        if method == "transition.abort":
            pytest.fail("an already-running supervisor rollback must not be aborted")
        pytest.fail(f"unexpected control method: {method}")

    controller = ModelTransitionController(
        service,
        _control(request),
        current,
        factory,
        poll_interval_s=0,
    )
    controller.request_transition("new", _REQUEST_ID, True)
    _wait_until(lambda: service.complete_model_transition.called)

    factory.assert_called_once_with()
    assert events.index("transition.binding_ready") < events.index("transition.commit")
    assert events.index("transition.commit") < events.index("activate")
    assert events.index("activate") < events.index("transition.activated")
    assert events.index("transition.activated") < events.index("complete")
    assert events.index("complete") < events.index("close_previous")
    service.retire_conversations_for_model_transition.assert_called_once_with()
    service.activate_model_target.assert_called_once_with(recovered, recovered.manifest)
    service.mark_model_unavailable.assert_not_called()
    current.close.assert_called_once_with(timeout_s=2.0)
    recovered.close.assert_not_called()
    snapshot = controller.snapshot()
    assert snapshot["target_available"] is True
    assert snapshot["active"]["profile_id"] == "old"
    assert snapshot["active"]["manifest"] == recovered.manifest
    assert snapshot["operations"][0]["status"] == "failed_recovered"
    replay = controller.request_transition("new", _REQUEST_ID, True)
    assert replay["replayed"] is True
    assert replay["operation"]["status"] == "failed_recovered"

    controller.close()
    recovered.close.assert_called_once_with(timeout_s=2.0)


def test_failed_rollback_terminal_marks_service_unavailable_without_rebinding() -> None:
    service = _service()
    current = _target(_OLD_FINGERPRINT)
    retirement_ready = False
    retired = False
    abort_seen = False

    def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal abort_seen, retirement_ready, retired
        del params
        if method == "transition.begin":
            return {"operation": _operation(), "replayed": False}
        if method == "transition.retirement_ready":
            retirement_ready = True
            return {"operation": _operation(phase="flushing_pre_retirement")}
        if method == "transition.retired":
            retired = True
            return {"operation": _operation(phase="flushing_post_retirement")}
        if method == "state.get" and not abort_seen:
            if not retirement_ready:
                return _state(transition=_operation(phase="flushing_pre_retirement"))
            if not retired:
                return _state(transition=_operation(phase="awaiting_conversation_retirement"))
            return _state(transition=_operation(phase="awaiting_operator_commit"))
        if method == "transition.abort":
            abort_seen = True
            return {"operation": _operation(phase="aborting")}
        if method == "state.get":
            terminal = _operation(
                status="failed_unavailable",
                phase="unavailable",
                generation=5,
            )
            return _state(
                transition=None,
                target_available=False,
            ) | {"operations": [terminal]}
        return {"operation": _operation(phase="awaiting_operator_commit")}

    factories = iter([RuntimeError("candidate failed")])

    def factory() -> RemoteTargetClient:
        value = next(factories)
        raise value

    controller = ModelTransitionController(
        service,
        _control(request),
        current,
        factory,
        poll_interval_s=0,
    )
    controller.request_transition("new", _REQUEST_ID, True)
    _wait_until(lambda: service.mark_model_unavailable.called)
    service.activate_model_target.assert_not_called()
    service.complete_model_transition.assert_not_called()
    assert controller.snapshot()["target_available"] is False
    controller.close()


def test_lost_control_after_retirement_never_guesses_and_marks_target_unavailable() -> None:
    service = _service()
    retirement_ready = False
    retired = False

    def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal retirement_ready, retired
        del params
        if method == "transition.begin":
            return {"operation": _operation(), "replayed": False}
        if method == "transition.retirement_ready":
            retirement_ready = True
            return {"operation": _operation(phase="flushing_pre_retirement")}
        if method == "transition.retired":
            retired = True
            return {"operation": _operation(phase="flushing_post_retirement")}
        if method == "state.get":
            if not retirement_ready:
                return _state(transition=_operation(phase="flushing_pre_retirement"))
            if not retired:
                return _state(transition=_operation(phase="awaiting_conversation_retirement"))
            raise ControlProtocolError("control_eof")
        return {"operation": _operation()}

    controller = ModelTransitionController(
        service,
        _control(request),
        _target(_OLD_FINGERPRINT),
        lambda: _target(_NEW_FINGERPRINT),
        poll_interval_s=0,
    )
    controller.request_transition("new", _REQUEST_ID, True)
    _wait_until(lambda: service.mark_model_unavailable.called)
    assert controller.snapshot()["target_available"] is False
    service.abort_model_transition.assert_not_called()
    with pytest.raises(OperatorError) as captured:
        controller.request_transition("new", "switch_ponmlkjihgfedcba", True)
    assert (captured.value.status, captured.value.code) == (
        503,
        "model_control_unavailable",
    )
    controller.close()
