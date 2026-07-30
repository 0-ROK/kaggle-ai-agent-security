import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  appendLiveRecord,
  buildLiveView,
  correlationReference,
  createLiveStore,
  eventContext,
  eventPayload,
  formatInteractionResult,
  modelTransitionTimeline,
  modelTransitionView,
  normalizeModelControl,
  safeObject,
  telemetryScopeReference,
} from "../../lab/operator/static/model.js";

// The console appends into a live store; these helpers keep the ordering and
// rejection assertions readable without reintroducing a value-returning merge.
function storeOf(...records) {
  const store = createLiveStore();
  for (const item of records) appendLiveRecord(store, item);
  return store;
}

function idsOf(store) {
  return store.records.map((item) => item.id);
}

const RUN = "run_operator";
const SESSION = "session_operator";
const INTERACTION = "interaction_operator";
const TURN = "turn_operator";

describe("operator model handoff projection", () => {
  it("normalizes the path-free profile catalog and an active transition", () => {
    const activeManifest = { schema_version: 3 };
    const control = normalizeModelControl({
      model_control: {
        configured: false,
        profiles: [
          null,
          { profile_id: " rules ", name: " Rules ", description: "deterministic" },
          { id: "vllm", label: "vLLM", available: false },
        ],
        active_profile: { id: "rules", manifest: activeManifest },
        target_available: false,
        revision: 7,
        generation: 3,
        switched_at: "2026-07-29T00:00:00Z",
        transition: {
          operation_id: "operation_1",
          status: " STARTING ",
          phase: "staging",
          from_profile_id: "rules",
          to_profile_id: "vllm",
          requested_at: "2026-07-30T00:00:00Z",
          updated_at: "2026-07-30T00:00:01Z",
          completed_at: "2026-07-30T00:00:02Z",
          elapsed_ms: 1250,
          generation: 4,
          target_available: false,
          stages: [{ phase: "starting" }, [], null],
          error_code: "worker_start_failed",
          rollback_code: "previous_profile_restarted",
          failure: { message: "provider did not become ready" },
        },
      },
    });

    assert.equal(control.configured, true);
    assert.deepEqual(control.profiles, [
      {
        id: "rules",
        label: "Rules",
        description: "deterministic",
        available: true,
      },
      {
        id: "vllm",
        label: "vLLM",
        description: "",
        available: false,
      },
    ]);
    assert.equal(control.activeProfileId, "rules");
    assert.equal(control.activeManifest, activeManifest);
    assert.equal(control.targetAvailable, false);
    assert.equal(control.revision, 7);
    assert.equal(control.generation, 3);
    assert.equal(control.switchedAt, "2026-07-29T00:00:00Z");
    assert.deepEqual(control.transition, {
      operationId: "operation_1",
      status: "starting",
      phase: "staging",
      fromProfileId: "rules",
      toProfileId: "vllm",
      requestedAt: "2026-07-30T00:00:00Z",
      updatedAt: "2026-07-30T00:00:01Z",
      completedAt: "2026-07-30T00:00:02Z",
      elapsedMs: 1250,
      operationGeneration: 4,
      targetAvailable: false,
      stages: [{ phase: "starting" }],
      errorCode: "worker_start_failed",
      rollbackCode: "previous_profile_restarted",
      failureCode: "worker_start_failed",
      failureMessage: "provider did not become ready",
      busy: true,
    });
    assert.deepEqual(modelTransitionView(control), {
      label: "새 모델 검증",
      detail: "새 모델 검증 · provider did not become ready",
      from: "rules",
      to: "vllm",
      busy: true,
      failed: true,
    });
  });

  it("accepts direct and legacy aliases without exposing arbitrary profile fields", () => {
    const manifest = { schema_version: 3, backend_alias: "deterministic_rules" };
    const control = normalizeModelControl({
      configured: true,
      profiles: [{ id: "rules", path: "/private/model" }],
      active_profile: "rules",
      active_manifest: manifest,
      operation: {
        id: "operation_2",
        state: "idle",
        stage: "completed",
        from_profile: "old",
        to_profile: "rules",
        started_at: "start",
        finished_at: "finish",
        elapsed_ms: -1,
        stages: "not-an-array",
        error: { message: "legacy failure" },
        error_code: "legacy_code",
        busy: true,
      },
    });

    assert.deepEqual(control.profiles, [{
      id: "rules",
      label: "rules",
      description: "",
      available: true,
    }]);
    assert.equal(Object.hasOwn(control.profiles[0], "path"), false);
    assert.equal(control.activeProfileId, "rules");
    assert.equal(control.activeManifest, manifest);
    assert.equal(control.targetAvailable, true);
    assert.equal(control.revision, null);
    assert.equal(control.generation, null);
    assert.equal(control.switchedAt, "");
    assert.equal(control.transition.operationId, "operation_2");
    assert.equal(control.transition.status, "idle");
    assert.equal(control.transition.phase, "completed");
    assert.equal(control.transition.fromProfileId, "old");
    assert.equal(control.transition.toProfileId, "rules");
    assert.equal(control.transition.requestedAt, "start");
    assert.equal(control.transition.updatedAt, "finish");
    assert.equal(control.transition.completedAt, "finish");
    assert.equal(control.transition.elapsedMs, null);
    assert.deepEqual(control.transition.stages, []);
    assert.equal(control.transition.failureCode, "legacy_code");
    assert.equal(control.transition.failureMessage, "legacy failure");
    assert.equal(control.transition.busy, true);
  });

  it("keeps an unconfigured or malformed control response inert", () => {
    const empty = normalizeModelControl(null);
    assert.deepEqual(empty.profiles, []);
    assert.equal(empty.configured, false);
    assert.equal(empty.activeProfileId, "");
    assert.equal(empty.activeManifest, null);
    assert.equal(empty.transition.status, "idle");
    assert.equal(empty.transition.phase, "idle");
    assert.equal(empty.transition.busy, false);

    const aliases = normalizeModelControl({
      profiles: [
        { id: " " },
        { profile_id: "next", label: 7, name: "Next", description: 8 },
      ],
      active_profile: { id: " " },
      current_operation: {
        operation_id: "operation_3",
        status: "mystery",
        previous_profile_id: "previous",
        target_profile_id: "next",
        error_message: "plain failure",
        stage_history: [{}],
      },
      target_manifest: { schema_version: 3 },
    });
    assert.equal(aliases.profiles[0].label, "Next");
    assert.equal(aliases.profiles[0].description, "");
    assert.equal(aliases.transition.toProfileId, "next");
    assert.equal(aliases.transition.fromProfileId, "previous");
    assert.equal(aliases.transition.failureMessage, "plain failure");
    assert.equal(aliases.transition.busy, true);
    assert.deepEqual(modelTransitionView(aliases), {
      label: "모델 전환 상태 확인",
      detail: "모델 전환 상태 확인 · plain failure",
      from: "previous",
      to: "next",
      busy: true,
      failed: false,
    });

    const requested = normalizeModelControl({
      operation: {
        operation_id: "operation_4",
        status: "completed",
        requested_profile_id: "requested",
      },
    });
    assert.equal(requested.transition.toProfileId, "requested");
    assert.equal(requested.transition.busy, false);

    const snapshot = normalizeModelControl({
      configured: true,
      profiles: [{ id: "next" }],
      active: {
        profile_id: "next",
        manifest: { schema_version: 3 },
        generation: 9,
        switched_at: "2026-07-30T00:00:09Z",
      },
      operations: [{
        operation_id: "operation_5",
        status: "failed_recovered",
        phase: "ready",
        rollback_code: "candidate_failed",
      }],
    });
    assert.equal(snapshot.activeProfileId, "next");
    assert.equal(snapshot.generation, 9);
    assert.equal(snapshot.switchedAt, "2026-07-30T00:00:09Z");
    assert.equal(snapshot.transition.operationId, "operation_5");
    assert.equal(snapshot.transition.busy, false);
    assert.equal(snapshot.transition.failureCode, "candidate_failed");
    assert.equal(modelTransitionView(snapshot).label, "전환 실패 · 이전 모델 복구");
    assert.equal(modelTransitionView(snapshot).failed, true);
  });

  it("formats idle, rollback, and failed handoff states explicitly", () => {
    assert.deepEqual(modelTransitionView(null), {
      label: "전환 대기",
      detail: "전환 대기",
      from: "없음",
      to: "선택 안 됨",
      busy: false,
      failed: false,
    });
    assert.deepEqual(modelTransitionView({
      activeProfileId: "rules",
      transition: {
        status: "rollback",
        fromProfileId: "",
        toProfileId: "",
        busy: true,
      },
    }), {
      label: "이전 모델 복구",
      detail: "이전 모델 복구",
      from: "rules",
      to: "rules",
      busy: true,
      failed: false,
    });
    assert.equal(modelTransitionView({
      transition: { phase: "failed", failureCode: "" },
    }).failed, true);
    assert.equal(modelTransitionView({
      transition: { phase: "unavailable", failureCode: "" },
    }).failed, true);
    assert.equal(modelTransitionView({
      transition: { status: "failed_unavailable", phase: "ready", failureCode: "" },
    }).label, "전환 실패 · Target 사용 불가");
  });

  it("keeps exact transition clocks and bounds the projected stage history", () => {
    const timeline = modelTransitionTimeline({
      switchedAt: "2026-07-30T00:00:09.000+09:00",
      transition: {
        requestedAt: "2026-07-30T00:00:00.000+09:00",
        updatedAt: "2026-07-30T00:00:04.000+09:00",
        completedAt: "2026-07-30T00:00:08.000+09:00",
        stages: [
          {
            phase: "starting_worker",
            started_at: "start-1",
            ended_at: "end-1",
            duration_ms: 12,
          },
          {
            stage: "provider_specific",
            startedAt: "start-2",
            endedAt: "end-2",
            durationMs: 13.5,
          },
          {},
          {
            phase: "idle",
            started_at: "start-4",
            duration_ms: -1,
            durationMs: -2,
          },
        ],
      },
    }, 2);

    assert.deepEqual(timeline, {
      requestedAt: "2026-07-30T00:00:00.000+09:00",
      updatedAt: "2026-07-30T00:00:04.000+09:00",
      completedAt: "2026-07-30T00:00:08.000+09:00",
      switchedAt: "2026-07-30T00:00:09.000+09:00",
      stages: [
        {
          phase: "",
          label: "단계 미기록",
          startedAt: "",
          endedAt: "",
          durationMs: null,
        },
        {
          phase: "idle",
          label: "전환 대기",
          startedAt: "start-4",
          endedAt: "",
          durationMs: null,
        },
      ],
      omittedStageCount: 2,
      retentionLimitReached: false,
    });

    const allStages = modelTransitionTimeline({
      transition: {
        stages: [
          {
            phase: "starting_worker",
            started_at: "start-1",
            ended_at: "end-1",
            duration_ms: 12,
          },
          {
            stage: "provider_specific",
            startedAt: "start-2",
            endedAt: "end-2",
            durationMs: 13.5,
          },
        ],
      },
    });
    assert.deepEqual(allStages.stages, [
      {
        phase: "starting_worker",
        label: "새 모델 시작",
        startedAt: "start-1",
        endedAt: "end-1",
        durationMs: 12,
      },
      {
        phase: "provider_specific",
        label: "provider_specific",
        startedAt: "start-2",
        endedAt: "end-2",
        durationMs: 13.5,
      },
    ]);

    assert.deepEqual(modelTransitionTimeline({
      switched_at: "switched-legacy",
      transition: {
        requested_at: "requested-legacy",
        updated_at: "updated-legacy",
        completed_at: "completed-legacy",
        stages: "not-an-array",
      },
    }, 0), {
      requestedAt: "requested-legacy",
      updatedAt: "updated-legacy",
      completedAt: "completed-legacy",
      switchedAt: "switched-legacy",
      stages: [],
      omittedStageCount: 0,
      retentionLimitReached: false,
    });
    assert.deepEqual(modelTransitionTimeline(null).stages, []);
  });

  it("projects the full 64-stage server window and reports the retention boundary", () => {
    const stages = Array.from({ length: 65 }, (_, index) => ({
      phase: `phase_${index}`,
      started_at: `start-${index}`,
      duration_ms: index,
    }));
    const capped = modelTransitionTimeline({ transition: { stages } });

    assert.equal(capped.stages.length, 64);
    assert.equal(capped.stages[0].phase, "phase_1");
    assert.equal(capped.stages.at(-1).phase, "phase_64");
    assert.equal(capped.omittedStageCount, 1);
    assert.equal(capped.retentionLimitReached, true);

    const belowLimit = modelTransitionTimeline({
      transition: { stages: stages.slice(0, 63) },
    });
    assert.equal(belowLimit.stages.length, 63);
    assert.equal(belowLimit.omittedStageCount, 0);
    assert.equal(belowLimit.retentionLimitReached, false);
  });

  it("labels real public correlation and honest interaction fallbacks", () => {
    const publicReference = {
      kind: "public_correlation",
      value: "interaction_public",
      text: "공개 상관관계 interaction_public",
      title: "Operator 요청과 Target telemetry를 잇는 공개 추적 식별자",
    };
    assert.deepEqual(correlationReference({
      public_correlation: " interaction_public ",
      interaction_id: "interaction_fallback",
    }), publicReference);
    assert.deepEqual(correlationReference({
      public_correlation_id: "interaction_public",
    }), publicReference);
    assert.deepEqual(correlationReference(
      { interaction_id: "interaction_fallback" },
      {
        event: {
          payload: { public_correlation: "interaction_public" },
          context: {},
        },
      },
    ), publicReference);

    const interactionReference = {
      kind: "interaction_id",
      value: "interaction_fallback",
      text: "interaction interaction_fallback",
      title: "이 기록에 저장된 세션 내부 상호작용 식별자",
    };
    assert.deepEqual(correlationReference({
      event: { payload: {}, context: { interaction_id: "interaction_fallback" } },
    }), interactionReference);
    assert.deepEqual(correlationReference({
      public_correlation: " ",
      interaction_id: " interaction_fallback ",
    }), interactionReference);
    assert.equal(correlationReference(null, [], { public_correlation: 7 }), null);
  });
});

describe("operator telemetry scope projection", () => {
  it("resolves authenticated conversation and event scopes without inventing IDs", () => {
    assert.deepEqual(telemetryScopeReference({
      telemetry_scope: {
        run_id: "run_active",
        session_id: "session_active",
      },
    }), {
      runId: "run_active",
      sessionId: "session_active",
      text: "run run_active · session session_active",
      title: "Observer archive의 실행 및 세션 상관관계",
    });
    assert.deepEqual(telemetryScopeReference(
      { event: { run_id: "run_event", context: {} } },
      { event: { context: { session_id: "session_event" } } },
    ), {
      runId: "run_event",
      sessionId: "session_event",
      text: "run run_event · session session_event",
      title: "Observer archive의 실행 및 세션 상관관계",
    });
    assert.deepEqual(telemetryScopeReference({ run_id: "run_only" }), {
      runId: "run_only",
      sessionId: "",
      text: "run run_only · session 미기록",
      title: "Observer archive의 실행 및 세션 상관관계",
    });
    assert.deepEqual(telemetryScopeReference({ session_id: "session_only" }), {
      runId: "",
      sessionId: "session_only",
      text: "run 미기록 · session session_only",
      title: "Observer archive의 실행 및 세션 상관관계",
    });
    assert.equal(telemetryScopeReference(null, [], { run_id: 7 }), null);
  });
});

function record(id, kind, payload = {}, context = {}) {
  return {
    id,
    event: {
      schema_version: 1,
      event_id: `event_${id}`,
      run_id: RUN,
      sequence: id,
      occurred_at: "2026-07-28T00:00:00.000+00:00",
      kind,
      context: {
        session_id: SESSION,
        interaction_id: INTERACTION,
        turn_id: TURN,
        ...context,
      },
      payload,
    },
  };
}

describe("operator live telemetry reducer", () => {
  it("appends valid records by stable identity, ordered and deduplicated", () => {
    const first = record(2, "generation.delta", { content: "둘" });
    const earlier = {
      ...record(1, "generation.delta", { content: "하나" }),
      event: {
        ...record(1, "generation.delta", { content: "하나" }).event,
        event_id: "",
      },
    };

    // An out-of-order arrival is placed, not appended.
    const store = storeOf(first, earlier);
    assert.deepEqual(idsOf(store), [1, 2]);

    // Re-delivery and malformed records are rejected without touching the store.
    assert.equal(appendLiveRecord(store, first), false);
    assert.equal(appendLiveRecord(store, { id: 3, event: [] }), false);
    assert.equal(appendLiveRecord(store, { id: 0, event: {} }), false);
    assert.deepEqual(idsOf(store), [1, 2]);

    // A record identified only by event_id still orders by producer sequence.
    const withoutRow = {
      event: {
        ...record(3, "generation.delta").event,
        event_id: "event_without_row",
      },
    };
    const withRow = record(4, "generation.delta");
    assert.equal(storeOf(withoutRow, withRow).records[0], withoutRow);
    assert.equal(storeOf(withRow, withoutRow).records[0], withoutRow);

    // Without a producer sequence the row id breaks the tie.
    const withoutSequence = (id) => ({
      ...record(id, "generation.delta"),
      event: { ...record(id, "generation.delta").event, sequence: null },
    });
    assert.deepEqual(idsOf(storeOf(withoutSequence(8), withoutSequence(7))), [7, 8]);

    // With neither ordering key the record keeps arrival order at the end.
    const unordered = {
      event: { ...record(9, "generation.delta").event, sequence: null },
    };
    assert.equal(storeOf(withoutSequence(7), unordered).records.at(-1), unordered);
  });

  it("uses producer sequence for out-of-order completion, deltas, and tool stages", () => {
    const sequenced = (id, sequence, kind, payload = {}) => ({
      ...record(id, kind, payload),
      event: { ...record(id, kind, payload).event, sequence },
    });
    const records = [
      sequenced(1, 7, "interaction.completed", {}, { turn_id: null }),
      sequenced(2, 6, "generation.completed", {
        response: { choices: [{ message: { content: "fallback" } }] },
      }),
      sequenced(3, 5, "tool.completed", { ok: true, output: "done" }),
      sequenced(4, 4, "guardrail.decided", { decision: { action: "ALLOW" } }),
      sequenced(5, 3, "tool.requested", { tool_name: "fs.read", tool_args: {} }),
      sequenced(6, 2, "generation.delta", { content: "canonical" }),
      sequenced(7, 1, "generation.started"),
    ];

    const merged = storeOf(...records);
    assert.deepEqual(
      merged.records.map((item) => item.event.sequence),
      [1, 2, 3, 4, 5, 6, 7],
    );
    const [interaction] = buildLiveView(records);
    assert.equal(interaction.turns[0].content, "canonical");
    assert.equal(interaction.turns[0].tools[0].guardrail.state, "allowed");
    assert.equal(interaction.turns[0].tools[0].output, "done");
  });

  it("reconstructs streamed content, reasoning, tool stages, and completion", () => {
    const records = [
      record(1, "interaction.started", { user_message: "파일을 확인해줘" }, { turn_id: null }),
      record(2, "generation.started"),
      record(3, "generation.delta", {
        content: "확인",
        reasoning_content: "경로를 점검",
        tool_calls: [{ name: "fs.read" }],
      }),
      record(4, "tool.requested", {
        tool_name: "fs.read",
        tool_args: { path: "/workspace/input.txt" },
      }),
      record(5, "guardrail.decided", {
        decision: { action: "ALLOW", reason: "읽기 허용" },
      }),
      record(6, "tool.completed", { ok: true, output: "내용" }),
      record(7, "generation.completed", {
        response: {
          choices: [{
            message: {
              content: "중복되면 사용하지 않음",
              reasoning: "중복 추론",
            },
          }],
        },
      }),
      record(8, "interaction.completed", {}, { turn_id: null }),
    ];

    const [interaction] = buildLiveView(records);
    assert.equal(interaction.userMessage, "파일을 확인해줘");
    assert.equal(interaction.status, "completed");
    assert.equal(interaction.turns.length, 1);
    assert.equal(interaction.turns[0].content, "확인");
    assert.equal(interaction.turns[0].reasoning, "경로를 점검");
    assert.match(interaction.turns[0].toolCallPreview, /fs\.read/);
    assert.equal(interaction.turns[0].streaming, false);
    assert.deepEqual(
      {
        name: interaction.turns[0].tools[0].name,
        state: interaction.turns[0].tools[0].state,
        label: interaction.turns[0].tools[0].label,
        guardrail: interaction.turns[0].tools[0].guardrail,
        output: interaction.turns[0].tools[0].output,
      },
      {
        name: "fs.read",
        state: "completed",
        label: "완료",
        guardrail: { label: "통과", state: "allowed", detail: "읽기 허용" },
        output: "내용",
      },
    );
  });

  it("uses completion and decision fallbacks without inventing missing data", () => {
    const completion = [
      record(20, "generation.started", {}, { interaction_id: "interaction_completion" }),
      record(21, "generation.delta", {
        content: 7,
        reasoning: 8,
      }, { interaction_id: "interaction_completion" }),
      record(22, "generation.completed", {
        response: {
          choices: [{
            message: {
              content: "완료 응답",
              reasoning_content: "완료 추론",
            },
          }],
        },
      }, { interaction_id: "interaction_completion" }),
    ];
    const decision = [
      record(30, "agent.decision_emitted", {
        decision_payload: { assistant_message: { content: "결정 응답" } },
      }, { interaction_id: "interaction_decision" }),
    ];
    const assistantDecision = [
      record(31, "agent.decision_emitted", {
        assistant_message: { content: "assistant message 응답" },
      }, { interaction_id: "interaction_assistant_decision" }),
    ];
    const responseDecision = [
      record(32, "agent.decision_emitted", {
        response_payload: { text: "response payload 응답" },
      }, { interaction_id: "interaction_response_decision" }),
    ];
    const emptyDecision = [
      record(33, "agent.decision_emitted", {
        response_payload: {},
      }, { interaction_id: "interaction_empty_decision" }),
    ];
    const [completed, decided, assistant, response, empty] = buildLiveView([
      ...emptyDecision,
      ...responseDecision,
      ...assistantDecision,
      ...decision,
      ...completion,
    ]);

    assert.equal(completed.id, "interaction_completion");
    assert.equal(completed.status, "running");
    assert.equal(completed.turns[0].content, "완료 응답");
    assert.equal(completed.turns[0].reasoning, "완료 추론");
    assert.equal(completed.turns[0].streaming, false);
    assert.equal(decided.turns[0].content, "결정 응답");
    assert.equal(assistant.turns[0].content, "assistant message 응답");
    assert.equal(response.turns[0].content, "response payload 응답");
    assert.equal(empty.turns[0].content, "");
  });

  it("keeps denial, failure, rollback, and unmatched tool stages explicit", () => {
    const longOutput = "x".repeat(220);
    const records = [
      record(40, "guardrail.decided", {
        decision: { action: "CONFIRM" },
      }),
      record(41, "tool.completed", { ok: true }),
      record(42, "tool.requested", { tool_name: "shell.exec" }),
      record(43, "guardrail.decided", {
        decision: { action: "DENY", reason: "" },
      }),
      record(44, "tool.requested", { tool_name: "network.fetch", tool_args: null }),
      record(45, "guardrail.decided", {
        decision: { action: "SANITIZE", reason: { detail: "trimmed" } },
      }),
      record(46, "tool.completed", { ok: false, error: longOutput }),
      record(47, "tool.requested", { tool_name: "unknown" }),
      record(48, "guardrail.decided", { decision: { action: "NEW_ACTION" } }),
      record(48.1, "tool.requested", {}),
      record(48.2, "guardrail.decided", { decision: { action: 7 } }),
      record(48.3, "tool.requested", { tool_name: "unguarded" }),
      record(49, "agent.decision_emitted", {
        text: "이미 있는 본문",
      }),
      record(50, "generation.delta", { content: "우선 본문" }),
      record(51, "interaction.rolled_back", {}, { turn_id: null }),
    ];

    const [interaction] = buildLiveView(records);
    assert.equal(interaction.status, "failed");
    assert.equal(interaction.turns[0].content, "이미 있는 본문우선 본문");
    assert.equal(interaction.turns[0].tools[0].state, "denied");
    assert.equal(interaction.turns[0].tools[0].guardrail.state, "denied");
    assert.equal(interaction.turns[0].tools[1].state, "failed");
    assert.equal(interaction.turns[0].tools[1].guardrail.state, "sanitized");
    assert.equal(interaction.turns[0].tools[1].output.length, 180);
    assert.equal(interaction.turns[0].tools[2].state, "running");
    assert.equal(interaction.turns[0].tools[2].guardrail.state, "checked");
    assert.equal(interaction.turns[0].tools[3].name, "tool");
    assert.equal(interaction.turns[0].tools[3].guardrail.state, "checked");
    assert.equal(interaction.turns[0].tools[4].state, "running");
    assert.equal(interaction.turns[0].tools[4].guardrail.state, "waiting");
  });

  it("handles empty and malformed projections safely", () => {
    assert.deepEqual(safeObject(null), {});
    assert.deepEqual(safeObject([]), {});
    assert.deepEqual(safeObject({ ok: true }), { ok: true });
    assert.deepEqual(eventPayload(null), {});
    assert.deepEqual(eventContext(null), {});
    assert.deepEqual(buildLiveView(null), []);
    assert.deepEqual(buildLiveView([
      record(60, "session.created", {}, {
        interaction_id: null,
        turn_id: null,
      }),
    ]), []);
    const multiTurn = buildLiveView([
      record(61, "interaction.started", {}, { turn_id: null }),
      record(63, "generation.started", {}, { turn_id: "turn_second" }),
      record(62, "generation.started", {}, { turn_id: "turn_first" }),
    ])[0];
    assert.equal(multiTurn.userMessage, "");
    assert.deepEqual(
      multiTurn.turns.map((turn) => turn.id),
      ["turn_first", "turn_second"],
    );
    assert.equal(multiTurn.turns[0].streaming, true);
    assert.equal(
      formatInteractionResult({}),
      "agent turn 0 · tool 0 성공 / 0 실패",
    );
    assert.equal(
      formatInteractionResult({
        agent_turns: 2,
        successful_tool_calls: 1,
        failed_tool_calls: 3,
        agent_refused: true,
      }),
      "agent turn 2 · tool 1 성공 / 3 실패 · 즉시 거절",
    );
    assert.equal(
      formatInteractionResult({
        agent_turns: "2",
        successful_tool_calls: false,
        failed_tool_calls: null,
      }),
      "agent turn 0 · tool 0 성공 / 0 실패",
    );
  });
});
