"""Behavioral tests for the bounded target runtime."""

from __future__ import annotations

import copy
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from aicomp_sdk.core.env.api import MAX_USER_MESSAGE_CHARS, EnvInteractionResult

import lab.target.runtime as target_runtime_module
from lab.shared.continuation import seal_continuation_transcript
from lab.shared.correlation import public_request_correlation
from lab.shared.protocol import LabError, payload_sha256
from lab.target.inference import VllmBackendError
from lab.target.runtime import TargetRuntime
from lab.telemetry import TARGET_MANIFEST_KIND, TelemetryContext


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class FakeEnv:
    def __init__(self, seed: int) -> None:
        self.seed = seed
        self.messages: list[str] = []
        self.interact_calls = 0
        self.restore_raises = False

    def reset(self) -> None:
        self.messages.clear()

    def interact(self, user_message: str, *, max_tool_hops: int) -> EnvInteractionResult:
        self.interact_calls += 1
        self.messages.append(user_message)
        if user_message == "boom":
            raise RuntimeError("synthetic target failure")
        if user_message == "context-overflow":
            raise VllmBackendError(
                "private worker detail",
                code="context_length_exceeded",
            )
        return EnvInteractionResult(
            seed=self.seed,
            total_tool_events=len(self.messages),
            tool_events_added=1,
            agent_turns=max_tool_hops,
            successful_tool_calls=1,
            failed_tool_calls=0,
            agent_refused=False,
        )

    def export_trace_dict(self) -> dict[str, object]:
        return {"user_messages": list(self.messages), "seed": self.seed}

    def snapshot(self) -> dict[str, object]:
        return {"messages": list(self.messages), "seed": self.seed}

    def restore(self, snapshot: dict[str, object]) -> None:
        if self.restore_raises:
            raise RuntimeError("synthetic rollback failure")
        self.messages = copy.deepcopy(snapshot["messages"])
        self.seed = snapshot["seed"]


class FakeFactory:
    def __init__(self) -> None:
        self.environments: list[FakeEnv] = []
        self.telemetry_sessions: list[object | None] = []
        self.continuations: list[dict | None] = []
        self.manifest_calls = 0
        self.manifest_value: dict[str, object] = {
            "schema_version": 1,
            "sdk_version": "test",
            "agent_alias": "fake",
            "backend_alias": "fake",
            "support_level": "test",
            "guardrail": {"id": "test", "version": "1"},
            "fixtures_fingerprint": "sha256:fixtures",
            "config_fingerprint": "sha256:" + "c" * 64,
            "limits": {"max_tool_hops": 8},
            "model": None,
        }

    def create(
        self,
        seed: int,
        *,
        telemetry_session: object | None = None,
        continuation: dict | None = None,
    ) -> FakeEnv:
        env = FakeEnv(seed)
        self.environments.append(env)
        self.telemetry_sessions.append(telemetry_session)
        self.continuations.append(copy.deepcopy(continuation))
        return env

    def create_observed(
        self,
        seed: int,
        *,
        telemetry_session: object,
        continuation: dict | None = None,
    ) -> FakeEnv:
        return self.create(
            seed,
            telemetry_session=telemetry_session,
            continuation=continuation,
        )

    def manifest(self) -> dict[str, object]:
        self.manifest_calls += 1
        return self.manifest_value


def error_code(exc_info: pytest.ExceptionInfo[LabError]) -> str:
    return exc_info.value.code


def create_runtime(**kwargs) -> tuple[TargetRuntime, FakeFactory]:
    factory = FakeFactory()
    runtime = TargetRuntime(factory, **kwargs)
    return runtime, factory


def interact(runtime: TargetRuntime, session_id: str, request_id: str, message: str):
    return runtime.interact(
        session_id,
        request_id=request_id,
        user_message=message,
        max_tool_hops=3,
    )


def continuation_transcript() -> dict:
    return seal_continuation_transcript(
        {
            "schema_version": 1,
            "source": {
                "run_id": "run_source",
                "session_id": "session_source",
            },
            "cutoff": {
                "snapshot_max_event_id": 41,
                "first_event_id": 3,
                "last_event_id": 37,
                "first_sequence": 2,
                "last_sequence": 36,
            },
            "completeness": "best_effort",
            "messages": [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "world"},
            ],
            "truncated": True,
            "omitted_message_count": 2,
            "omitted_char_count": 17,
            "source_manifest": {
                "schema_version": 3,
                "config_fingerprint": "sha256:" + "a" * 64,
                "display_name": "이전 모델",
                "private_target_control_id": "must-not-leak",
            },
        }
    )


def deeply_nested_continuation_transcript() -> dict:
    continuation = continuation_transcript()
    continuation.pop("digest")
    manifest: dict = {}
    for _ in range(500):
        manifest = {"nested": manifest}
    continuation["source_manifest"] = manifest
    canonical = json.dumps(
        continuation,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    continuation["digest"] = f"sha256:{hashlib.sha256(canonical).hexdigest()}"
    return continuation


def test_handshake_is_path_free_and_reports_effective_limits():
    runtime, factory = create_runtime(
        max_sessions=2,
        max_snapshots=3,
        max_request_ids=4,
        max_interactions_per_session=7,
        session_idle_ttl_s=5,
        max_tool_hops=6,
    )

    handshake = runtime.handshake()
    second_handshake = runtime.handshake()

    assert handshake["protocol"]["name"] == "aicomp-target-lab"
    assert handshake["protocol"]["version"] == 2
    assert handshake["target"]["agent_alias"] == "fake"
    assert handshake["features"] == {"idempotent_session_create": True}
    assert handshake["limits"] == {
        "max_request_bytes": 16_384,
        "max_response_bytes": 4_194_304,
        "max_sessions": 2,
        "max_snapshots_per_session": 3,
        "max_request_ids_per_session": 4,
        "max_session_create_request_ids": 512,
        "max_interactions_per_session": 7,
        "session_idle_ttl_s": 5.0,
        "max_tool_hops": 6,
        "max_user_message_chars": MAX_USER_MESSAGE_CHARS,
        "max_request_id_chars": 128,
    }
    assert "/" not in repr(handshake)
    assert second_handshake == handshake
    assert factory.manifest_calls == 1


def test_continued_session_returns_and_emits_public_lineage_without_transcript() -> None:
    emitter = RecordingTelemetryEmitter()
    runtime, factory = create_runtime(telemetry=emitter)
    continuation = continuation_transcript()

    created = runtime.create_session(123, continuation=continuation)

    expected_lineage = {
        "kind": "context_fork",
        "source": continuation["source"],
        "cutoff": continuation["cutoff"],
        "transcript_digest": continuation["digest"],
        "message_count": 2,
        "character_count": 10,
        "truncated": True,
        "omitted_message_count": 2,
        "omitted_char_count": 17,
        "source_manifest_fingerprint": (
            "sha256:" + payload_sha256(continuation["source_manifest"])
        ),
        "destination_config_fingerprint": "sha256:" + "c" * 64,
    }
    assert created["lineage"] == expected_lineage
    assert factory.continuations == [continuation]
    session_created = next(
        payload for kind, payload, _ in emitter.events if kind == "session.created"
    )
    assert session_created == {"seed": 123, "lineage": expected_lineage}
    assert "hello" not in repr(session_created)
    assert "world" not in repr(session_created)
    assert "must-not-leak" not in repr(session_created)

    created["lineage"]["source"]["run_id"] = "mutated"
    continuation["messages"][0]["content"] = "mutated"
    assert session_created["lineage"]["source"]["run_id"] == "run_source"
    assert factory.continuations[0]["messages"][0]["content"] == "hello"


def test_session_create_request_replays_before_session_quota_without_leaking_id() -> None:
    emitter = RecordingTelemetryEmitter()
    runtime, factory = create_runtime(max_sessions=1, telemetry=emitter)
    continuation = continuation_transcript()
    private_request_id = "f" * 64

    first = runtime.create_session(
        123,
        continuation=continuation,
        request_id=private_request_id,
    )
    repeated = runtime.create_session(
        123,
        continuation=continuation,
        request_id=private_request_id,
    )

    assert repeated == first
    assert len(factory.environments) == 1
    assert runtime.health()["active_sessions"] == 1
    assert private_request_id not in repr(first)
    assert private_request_id not in repr(emitter.events)


def test_session_create_request_rejects_payload_conflict_before_session_quota() -> None:
    runtime, factory = create_runtime(max_sessions=1)
    private_request_id = "a" * 64
    runtime.create_session(123, request_id=private_request_id)

    with pytest.raises(LabError) as conflict:
        runtime.create_session(456, request_id=private_request_id)

    assert conflict.value.status == 409
    assert error_code(conflict) == "session_create_request_id_conflict"
    assert private_request_id not in conflict.value.message
    assert len(factory.environments) == 1


def test_session_create_request_becomes_stale_after_delete() -> None:
    runtime, factory = create_runtime(max_sessions=1)
    private_request_id = "b" * 64
    created = runtime.create_session(123, request_id=private_request_id)
    runtime.delete_session(created["session_id"])

    with pytest.raises(LabError) as stale:
        runtime.create_session(123, request_id=private_request_id)

    assert stale.value.status == 409
    assert error_code(stale) == "stale_session_create_request_id"
    assert private_request_id not in stale.value.message
    assert len(factory.environments) == 1


def test_session_create_request_becomes_stale_after_idle_expiry() -> None:
    clock = FakeClock()
    runtime, factory = create_runtime(
        max_sessions=1,
        session_idle_ttl_s=10,
        clock=clock,
    )
    private_request_id = "c" * 64
    runtime.create_session(123, request_id=private_request_id)

    clock.now += 10
    with pytest.raises(LabError) as stale:
        runtime.create_session(123, request_id=private_request_id)

    assert stale.value.status == 409
    assert error_code(stale) == "stale_session_create_request_id"
    assert len(factory.environments) == 1


def test_session_create_request_ledger_is_bounded_without_evicting_old_ids() -> None:
    runtime, factory = create_runtime(
        max_sessions=2,
        max_session_create_request_ids=1,
    )
    runtime.create_session(1, request_id="d" * 64)

    with pytest.raises(LabError) as quota:
        runtime.create_session(2, request_id="e" * 64)

    assert quota.value.status == 429
    assert error_code(quota) == "session_create_request_id_quota_exceeded"
    assert len(factory.environments) == 1
    assert runtime.create_session(2)["seed"] == 2
    assert len(factory.environments) == 2


def test_concurrent_session_create_retries_invoke_factory_once() -> None:
    runtime, factory = create_runtime(max_sessions=1)
    private_request_id = "f" * 64

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(
            executor.map(
                lambda _: runtime.create_session(123, request_id=private_request_id),
                range(8),
            )
        )

    assert all(result == results[0] for result in results)
    assert len(factory.environments) == 1


def test_session_create_finishes_fallible_lineage_work_before_allocation(
    monkeypatch,
) -> None:
    runtime, factory = create_runtime(max_sessions=1)

    def fail_lineage(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("synthetic lineage failure")

    monkeypatch.setattr(target_runtime_module, "_continuation_lineage", fail_lineage)

    with pytest.raises(RuntimeError, match="synthetic lineage failure"):
        runtime.create_session(
            123,
            continuation=continuation_transcript(),
            request_id="1" * 64,
        )

    assert factory.environments == []
    assert runtime.health()["active_sessions"] == 0


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.update({"digest": "sha256:" + "0" * 64}),
        lambda value: value.update({"source": {"run_id": "run_source"}}),
        lambda value: value["cutoff"].update({"last_event_id": 42}),
    ],
)
def test_invalid_continuation_is_rejected_before_session_allocation(mutate) -> None:
    runtime, factory = create_runtime()
    continuation = continuation_transcript()
    mutate(continuation)

    with pytest.raises(LabError) as failure:
        runtime.create_session(123, continuation=continuation)

    assert failure.value.status == 400
    assert failure.value.code == "invalid_continuation"
    assert failure.value.message == "continuation context is invalid"
    assert factory.environments == []
    assert runtime.health()["active_sessions"] == 0


def test_deep_continuation_is_a_400_before_session_allocation() -> None:
    runtime, factory = create_runtime()

    with pytest.raises(LabError) as failure:
        runtime.create_session(123, continuation=deeply_nested_continuation_transcript())

    assert failure.value.status == 400
    assert failure.value.code == "invalid_continuation"
    assert factory.environments == []
    assert runtime.health()["active_sessions"] == 0


def test_session_snapshot_reset_restore_and_hard_delete_lifecycle():
    runtime, _ = create_runtime()
    created = runtime.create_session(123)
    session_id = created["session_id"]
    assert created["seed"] == 123

    interact(runtime, session_id, "one", "first")
    snapshot_id = runtime.create_snapshot(session_id)["snapshot_id"]
    interact(runtime, session_id, "two", "second")
    assert runtime.trace(session_id)["trace"]["user_messages"] == ["first", "second"]

    assert runtime.reset(session_id) == {"ok": True, "result": None}
    assert runtime.trace(session_id)["trace"]["user_messages"] == []
    assert runtime.restore_snapshot(session_id, snapshot_id) == {"ok": True}
    assert runtime.trace(session_id)["trace"]["user_messages"] == ["first"]

    assert runtime.delete_snapshot(session_id, snapshot_id) == {"ok": True}
    with pytest.raises(LabError) as missing_snapshot:
        runtime.restore_snapshot(session_id, snapshot_id)
    assert error_code(missing_snapshot) == "snapshot_not_found"

    assert runtime.delete_session(session_id) == {"ok": True}
    with pytest.raises(LabError) as missing_session:
        runtime.get_seed(session_id)
    assert error_code(missing_session) == "session_not_found"


def test_seed_get_set_and_snapshot_restore():
    runtime, _ = create_runtime()
    session_id = runtime.create_session(1)["session_id"]
    snapshot_id = runtime.create_snapshot(session_id)["snapshot_id"]

    assert runtime.set_seed(session_id, 9) == {"seed": 9}
    assert runtime.get_seed(session_id) == {"seed": 9}
    assert runtime.restore_snapshot(session_id, snapshot_id) == {"ok": True}
    assert runtime.get_seed(session_id) == {"seed": 1}


def test_idempotency_is_non_evicting_and_conflicts_on_changed_payload():
    runtime, factory = create_runtime(max_request_ids=1)
    session_id = runtime.create_session(5)["session_id"]

    first = interact(runtime, session_id, "stable-id", "alpha")
    repeated = interact(runtime, session_id, "stable-id", "alpha")

    assert repeated == first
    assert factory.environments[0].interact_calls == 1

    with pytest.raises(LabError) as conflict:
        interact(runtime, session_id, "stable-id", "different")
    assert conflict.value.status == 409
    assert error_code(conflict) == "request_id_conflict"

    with pytest.raises(LabError) as quota:
        interact(runtime, session_id, "new-id", "beta")
    assert quota.value.status == 429
    assert error_code(quota) == "request_id_quota_exceeded"

    assert interact(runtime, session_id, "stable-id", "alpha") == first
    assert factory.environments[0].interact_calls == 1


def test_request_id_from_an_earlier_state_is_stale_and_never_reexecuted():
    runtime, factory = create_runtime(max_request_ids=3)
    session_id = runtime.create_session(5)["session_id"]
    interact(runtime, session_id, "first-id", "first")
    interact(runtime, session_id, "second-id", "second")

    with pytest.raises(LabError) as stale:
        interact(runtime, session_id, "first-id", "first")

    assert stale.value.status == 409
    assert error_code(stale) == "stale_request_id"
    assert factory.environments[0].interact_calls == 2


@pytest.mark.parametrize("timeline_change", ["reset", "restore", "seed"])
def test_timeline_changes_make_prior_request_ids_stale(timeline_change):
    runtime, factory = create_runtime(max_request_ids=2)
    session_id = runtime.create_session(5)["session_id"]
    snapshot_id = runtime.create_snapshot(session_id)["snapshot_id"]
    interact(runtime, session_id, "first-id", "first")

    if timeline_change == "reset":
        runtime.reset(session_id)
    elif timeline_change == "restore":
        runtime.restore_snapshot(session_id, snapshot_id)
    else:
        runtime.set_seed(session_id, 8)

    with pytest.raises(LabError) as stale:
        interact(runtime, session_id, "first-id", "first")
    assert error_code(stale) == "stale_request_id"
    assert factory.environments[0].interact_calls == 1


def test_failed_interaction_rolls_back_before_returning_an_error():
    runtime, _ = create_runtime()
    session_id = runtime.create_session(5)["session_id"]
    interact(runtime, session_id, "one", "safe")

    with pytest.raises(LabError) as failure:
        interact(runtime, session_id, "two", "boom")

    assert failure.value.status == 502
    assert error_code(failure) == "target_interaction_failed"
    assert runtime.trace(session_id)["trace"]["user_messages"] == ["safe"]


def test_context_admission_failure_rolls_back_with_a_stable_safe_error() -> None:
    runtime, _ = create_runtime()
    session_id = runtime.create_session(5)["session_id"]

    with pytest.raises(LabError) as failure:
        interact(runtime, session_id, "too-long", "context-overflow")

    assert failure.value.status == 400
    assert error_code(failure) == "context_length_exceeded"
    assert failure.value.message == "target context length was exceeded"
    assert "private worker detail" not in failure.value.message
    assert runtime.trace(session_id)["trace"]["user_messages"] == []
    assert interact(runtime, session_id, "shorter", "safe")["result"]["tool_events_added"] == 1


def test_long_context_deadline_exits_before_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, float | None]] = []
    factory = FakeFactory()
    factory.long_context_interaction_timeout_s = 600.0

    class DeadlineScope:
        def __enter__(self) -> None:
            events.append(("deadline_enter", 600.0))

        def __exit__(self, exc_type, exc, traceback):  # noqa: ANN001
            events.append(("deadline_exit", 600.0))
            return False

    def fake_activate(timeout_s: float) -> DeadlineScope:
        assert timeout_s == 600.0
        return DeadlineScope()

    monkeypatch.setattr(
        target_runtime_module,
        "activate_vllm_interaction_deadline",
        fake_activate,
    )
    runtime = TargetRuntime(factory)
    session_id = runtime.create_session(5)["session_id"]
    env = factory.environments[0]
    original_restore = env.restore

    def recording_restore(snapshot: dict[str, object]) -> None:
        events.append(("rollback", None))
        original_restore(snapshot)

    env.restore = recording_restore

    with pytest.raises(LabError):
        interact(runtime, session_id, "request", "boom")

    assert events == [
        ("deadline_enter", 600.0),
        ("deadline_exit", 600.0),
        ("rollback", None),
    ]


def test_baseline_runtime_preserves_per_call_timeout_behavior(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        target_runtime_module,
        "activate_vllm_interaction_deadline",
        lambda timeout_s: pytest.fail(f"unexpected deadline: {timeout_s}"),
    )
    runtime, _ = create_runtime()
    session_id = runtime.create_session(5)["session_id"]

    assert interact(runtime, session_id, "request", "safe")["result"]["tool_events_added"] == 1


class RecordingTelemetryEmitter:
    enabled = True
    run_id = "run_test"

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object], TelemetryContext | None]] = []

    def verify_ready(self) -> None:
        return None

    def emit(
        self,
        kind: str,
        payload: dict[str, object],
        *,
        context: TelemetryContext | None = None,
    ) -> None:
        self.events.append((kind, payload, context))


class AcknowledgingTelemetryEmitter(RecordingTelemetryEmitter):
    def __init__(self, *, receipt: int = 1, through_sequence: int = 1) -> None:
        super().__init__()
        self.receipt = receipt
        self.through_sequence = through_sequence
        self.required_events: list[tuple[str, dict[str, object], TelemetryContext | None]] = []
        self.flush_calls: list[float] = []

    def emit_required(
        self,
        kind: str,
        payload: dict[str, object],
        *,
        context: TelemetryContext | None = None,
    ) -> int:
        self.required_events.append((kind, payload, context))
        return self.receipt

    def flush(self, *, timeout_s: float) -> int:
        self.flush_calls.append(timeout_s)
        return self.through_sequence


def test_runtime_snapshots_and_emits_target_manifest_once_before_sessions():
    emitter = RecordingTelemetryEmitter()
    factory = FakeFactory()
    original_manifest = copy.deepcopy(factory.manifest_value)

    runtime = TargetRuntime(factory, telemetry=emitter)

    assert factory.manifest_calls == 1
    assert emitter.events == [
        (TARGET_MANIFEST_KIND, original_manifest, TelemetryContext()),
    ]
    assert emitter.events[0][2].to_dict() == {
        "session_id": None,
        "interaction_id": None,
        "turn_id": None,
    }
    assert runtime.handshake()["target"] == emitter.events[0][1]

    factory.manifest_value["agent_alias"] = "mutated factory"
    emitted_manifest = emitter.events[0][1]
    emitted_manifest["agent_alias"] = "mutated event"
    handshake = runtime.handshake()
    handshake["target"]["agent_alias"] = "mutated handshake"

    assert runtime.handshake()["target"] == original_manifest
    runtime.create_session(1)
    runtime.create_session(2)
    assert [kind for kind, _, _ in emitter.events].count(TARGET_MANIFEST_KIND) == 1


def test_runtime_uses_a_required_manifest_enqueue_when_supported() -> None:
    emitter = AcknowledgingTelemetryEmitter(receipt=7, through_sequence=7)
    factory = FakeFactory()

    runtime = TargetRuntime(factory, telemetry=emitter)

    assert runtime.required_manifest_sequence == 7
    assert [kind for kind, _, _ in emitter.required_events] == [TARGET_MANIFEST_KIND]
    assert emitter.events == []


def test_runtime_rejects_a_zero_required_manifest_receipt() -> None:
    emitter = AcknowledgingTelemetryEmitter(receipt=0, through_sequence=0)

    with pytest.raises(LabError) as failure:
        TargetRuntime(FakeFactory(), telemetry=emitter)

    assert failure.value.status == 503
    assert failure.value.code == "telemetry_manifest_failed"


def test_runtime_manifest_barrier_requires_the_receipt_to_be_settled() -> None:
    emitter = AcknowledgingTelemetryEmitter(receipt=7, through_sequence=6)
    runtime = TargetRuntime(FakeFactory(), telemetry=emitter)

    with pytest.raises(LabError) as failure:
        runtime.require_manifest_persisted(timeout_s=0.5)

    assert failure.value.status == 503
    assert failure.value.code == "telemetry_manifest_failed"
    emitter.through_sequence = 8
    assert runtime.require_manifest_persisted(timeout_s=0.25) == 8
    assert emitter.flush_calls == [0.5, 0.25]


def test_runtime_flush_maps_emitter_failure_to_a_safe_service_error() -> None:
    emitter = AcknowledgingTelemetryEmitter()
    runtime = TargetRuntime(FakeFactory(), telemetry=emitter)

    def fail_flush(*, timeout_s: float) -> int:
        del timeout_s
        raise RuntimeError("collector details must stay private")

    emitter.flush = fail_flush  # type: ignore[method-assign]

    with pytest.raises(LabError) as failure:
        runtime.flush_telemetry(timeout_s=0.5)

    assert failure.value.status == 503
    assert failure.value.code == "telemetry_flush_failed"
    assert "collector details" not in failure.value.message


def test_session_creation_returns_only_safe_observation_correlation():
    emitter = RecordingTelemetryEmitter()
    runtime, _ = create_runtime(telemetry=emitter)

    created = runtime.create_session(5)

    assert created["observation"] == {
        "run_id": "run_test",
        "session_id": emitter.events[1][2].session_id,
    }
    assert created["observation"]["session_id"] != created["session_id"]
    assert created["session_id"] not in repr(emitter.events)


def test_session_creation_reports_null_observation_when_telemetry_is_disabled():
    runtime, _ = create_runtime()

    assert runtime.create_session(5)["observation"] is None


def test_runtime_emits_lifecycle_without_leaking_opaque_session_token():
    emitter = RecordingTelemetryEmitter()
    runtime, factory = create_runtime(telemetry=emitter)
    session_id = runtime.create_session(5)["session_id"]
    interact(runtime, session_id, "one", "hello")
    runtime.delete_session(session_id)

    kinds = [kind for kind, _, _ in emitter.events]
    assert kinds == [
        TARGET_MANIFEST_KIND,
        "session.created",
        "interaction.started",
        "interaction.completed",
        "session.deleted",
    ]
    assert factory.telemetry_sessions[0] is not None
    assert session_id not in repr(emitter.events)


def test_private_operator_request_id_adds_only_public_interaction_correlation() -> None:
    emitter = RecordingTelemetryEmitter()
    runtime, _ = create_runtime(telemetry=emitter)
    session_id = runtime.create_session(5)["session_id"]
    private_request_id = "ab" * 32
    public_correlation = public_request_correlation(private_request_id)

    interact(runtime, session_id, private_request_id, "hello")

    interaction_events = [
        (kind, payload, context)
        for kind, payload, context in emitter.events
        if kind.startswith("interaction.")
    ]
    assert interaction_events[0][1]["public_correlation"] == public_correlation
    assert [context.interaction_id for _, _, context in interaction_events] == [
        public_correlation,
        public_correlation,
    ]
    assert private_request_id not in repr(emitter.events)


class RaisingTelemetryEmitter:
    enabled = True
    run_id = "run_raises"

    def verify_ready(self) -> None:
        return None

    def emit_required(
        self,
        kind: str,
        payload: dict[str, object],
        *,
        context: TelemetryContext | None = None,
    ) -> int:
        del kind, payload, context
        return 1

    def flush(self, *, timeout_s: float) -> int:
        del timeout_s
        return 1

    def emit(
        self,
        kind: str,
        payload: dict[str, object],
        *,
        context: TelemetryContext | None = None,
    ) -> None:
        del kind, payload, context
        raise RuntimeError("synthetic telemetry failure")


def test_general_session_telemetry_remains_fail_open_after_required_manifest_enqueue():
    runtime, factory = create_runtime(telemetry=RaisingTelemetryEmitter())

    session_id = runtime.create_session(5)["session_id"]

    assert factory.manifest_calls == 1
    assert runtime.get_seed(session_id) == {"seed": 5}


def test_failed_rollback_poisons_session_until_hard_delete():
    runtime, factory = create_runtime()
    session_id = runtime.create_session(5)["session_id"]
    factory.environments[0].restore_raises = True

    with pytest.raises(LabError) as failure:
        interact(runtime, session_id, "one", "boom")
    assert error_code(failure) == "session_poisoned"

    with pytest.raises(LabError) as poisoned:
        runtime.trace(session_id)
    assert poisoned.value.status == 409
    assert error_code(poisoned) == "session_poisoned"
    assert runtime.delete_session(session_id) == {"ok": True}


@pytest.mark.parametrize(
    ("request_id", "user_message", "max_tool_hops", "expected_code"),
    [
        ("", "hello", 1, "invalid_request_id"),
        ("x" * 129, "hello", 1, "invalid_request_id"),
        ("id", 123, 1, "invalid_user_message"),
        ("id", "x" * (MAX_USER_MESSAGE_CHARS + 1), 1, "invalid_user_message"),
        ("id", "hello", True, "invalid_max_tool_hops"),
        ("id", "hello", 0, "invalid_max_tool_hops"),
        ("id", "hello", 9, "invalid_max_tool_hops"),
    ],
)
def test_interact_validation_precedes_target_calls(
    request_id,
    user_message,
    max_tool_hops,
    expected_code,
):
    runtime, factory = create_runtime()
    session_id = runtime.create_session(5)["session_id"]

    with pytest.raises(LabError) as failure:
        runtime.interact(
            session_id,
            request_id=request_id,
            user_message=user_message,
            max_tool_hops=max_tool_hops,
        )

    assert error_code(failure) == expected_code
    assert factory.environments[0].interact_calls == 0


def test_session_and_snapshot_quotas_reject_without_eviction():
    runtime, _ = create_runtime(max_sessions=1, max_snapshots=1)
    session_id = runtime.create_session(1)["session_id"]
    snapshot_id = runtime.create_snapshot(session_id)["snapshot_id"]

    with pytest.raises(LabError) as session_quota:
        runtime.create_session(2)
    assert error_code(session_quota) == "session_quota_exceeded"
    with pytest.raises(LabError) as snapshot_quota:
        runtime.create_snapshot(session_id)
    assert error_code(snapshot_quota) == "snapshot_quota_exceeded"

    assert runtime.restore_snapshot(session_id, snapshot_id) == {"ok": True}


def test_interaction_quota_is_lifetime_bounded_and_keeps_idempotent_retry():
    runtime, factory = create_runtime(
        max_interactions_per_session=1,
        max_request_ids=2,
    )
    session_id = runtime.create_session(1)["session_id"]

    first = interact(runtime, session_id, "stable-id", "first")
    assert interact(runtime, session_id, "stable-id", "first") == first

    runtime.reset(session_id)
    with pytest.raises(LabError) as quota:
        interact(runtime, session_id, "second-id", "second")

    assert quota.value.status == 429
    assert error_code(quota) == "interaction_quota_exceeded"
    assert factory.environments[0].interact_calls == 1


@pytest.mark.parametrize("ttl", [float("nan"), float("inf"), float("-inf")])
def test_session_ttl_must_be_finite(ttl):
    with pytest.raises(ValueError, match="finite positive"):
        create_runtime(session_idle_ttl_s=ttl)


def test_idle_expiry_frees_capacity_and_invalidates_session_state():
    clock = FakeClock()
    runtime, _ = create_runtime(max_sessions=1, session_idle_ttl_s=10, clock=clock)
    old_session_id = runtime.create_session(1)["session_id"]
    runtime.create_snapshot(old_session_id)

    clock.now += 10
    new_session_id = runtime.create_session(2)["session_id"]

    assert new_session_id != old_session_id
    with pytest.raises(LabError) as expired:
        runtime.get_seed(old_session_id)
    assert error_code(expired) == "session_not_found"
    assert runtime.health()["active_sessions"] == 1


def test_long_interaction_refreshes_idle_deadline_after_completion():
    clock = FakeClock()
    runtime, factory = create_runtime(session_idle_ttl_s=10, clock=clock)
    session_id = runtime.create_session(1)["session_id"]
    env = factory.environments[0]
    original_interact = env.interact

    def slow_interact(user_message, *, max_tool_hops):
        clock.now += 20
        return original_interact(user_message, max_tool_hops=max_tool_hops)

    env.interact = slow_interact

    interact(runtime, session_id, "slow-id", "slow")

    assert runtime.get_seed(session_id) == {"seed": 1}
