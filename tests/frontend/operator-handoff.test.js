import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  captureTimelineAnchor,
  handoffOutcome,
  handoffPhaseProgress,
  handoffPollFreshness,
  handoffStagePresentation,
  handoffStageKey,
  isNearTimelineBottom,
  nextTimelineViewport,
  reconcileKeyedStageRows,
  restoreTimelineAnchor,
} from "../../lab/operator/static/handoff.js";

function fakeContainer() {
  return {
    children: [],
    insertBefore(node, reference) {
      const existingIndex = this.children.indexOf(node);
      if (existingIndex >= 0) this.children.splice(existingIndex, 1);
      const nextIndex = reference === null ? this.children.length : this.children.indexOf(reference);
      this.children.splice(nextIndex, 0, node);
      node.parent = this;
    },
    removeChild(node) {
      const index = this.children.indexOf(node);
      if (index >= 0) this.children.splice(index, 1);
      node.parent = null;
    },
  };
}

describe("operator model handoff lifecycle", () => {
  it("maps observed transition phases into five factual milestones", () => {
    const progress = handoffPhaseProgress({
      operationId: "operation_1",
      status: "running",
      phase: "starting_target",
      busy: true,
      stages: [
        { phase: "quiescing", startedAt: "start-1" },
        { phase: "stopping_target", startedAt: "start-2" },
        {
          phase: "starting_target",
          label: "새 Target 시작",
          startedAt: "start-3",
          durationMs: 8500,
        },
      ],
    });

    assert.deepEqual(progress.milestones, [
      { id: "archive", label: "기록 정리", state: "complete" },
      { id: "stop", label: "기존 모델 종료", state: "complete" },
      { id: "start", label: "새 모델 시작", state: "active" },
      { id: "verify", label: "무결성 검증", state: "pending" },
      { id: "activate", label: "연결 활성화", state: "pending" },
    ]);
    assert.equal(progress.context, "switch");
    assert.equal(progress.currentStageLabel, "새 Target 시작");
    assert.equal(progress.currentStageDurationMs, 8500);
  });

  it("distinguishes failure, recovery, and unavailable outcomes with safe codes", () => {
    const recovering = handoffOutcome({
      targetAvailable: false,
      transition: {
        operationId: "operation_2",
        status: "running",
        phase: "rolling_back",
        busy: true,
        targetAvailable: false,
        errorCode: "worker_start_failed",
        rollbackCode: "",
      },
    });
    assert.deepEqual(recovering, {
      state: "recovering",
      label: "전환 실패 · 이전 모델 복구 중",
      targetAvailable: false,
      error: {
        code: "worker_start_failed",
        label: "모델 Worker 시작 실패",
        text: "모델 Worker 시작 실패 (worker_start_failed)",
      },
      rollback: null,
      announcementKey: "operation_2|running|rolling_back|false",
    });

    assert.equal(handoffOutcome({
      transition: { status: "failed", phase: "ready", targetAvailable: true },
    }).label, "전환 실패 · 기존 모델 유지");
    assert.equal(handoffOutcome({
      transition: {
        status: "failed_recovered",
        phase: "ready",
        targetAvailable: true,
        rollbackCode: "previous_profile_restarted",
      },
    }).label, "전환 실패 · 이전 모델 복구 완료");
    assert.equal(handoffOutcome({
      transition: {
        status: "failed_unavailable",
        phase: "unavailable",
        targetAvailable: false,
        rollbackCode: "rollback_failed",
      },
    }).label, "전환 및 복구 실패 · Target 사용 불가");
  });

  it("labels repeated startup phases as recovery after rollback begins", () => {
    const progress = handoffPhaseProgress({
      operationId: "operation_3",
      status: "running",
      phase: "starting_target",
      busy: true,
      errorCode: "target_transition_failed",
      stages: [
        { phase: "quiescing", label: "새 요청 차단", startedAt: "start-1" },
        { phase: "stopping_target", label: "기존 Target 종료", startedAt: "start-2" },
        { phase: "starting_worker", label: "새 모델 시작", startedAt: "start-3" },
        { phase: "rolling_back", label: "이전 모델 복구", startedAt: "start-4" },
        {
          phase: "starting_target",
          label: "새 Target 시작",
          startedAt: "start-5",
          durationMs: 3200,
        },
      ],
    });

    assert.deepEqual(progress.milestones, [
      { id: "archive", label: "기록 정리", state: "complete" },
      { id: "stop", label: "기존 모델 종료", state: "complete" },
      { id: "start", label: "새 모델 시작", state: "failed" },
      { id: "verify", label: "무결성 검증", state: "pending" },
      { id: "activate", label: "연결 활성화", state: "pending" },
    ]);
    assert.equal(progress.context, "recovery");
    assert.equal(progress.currentStageLabel, "이전 Target 시작");
    assert.equal(progress.currentStageDurationMs, 3200);
    assert.equal(progress.recoveryState, "active");
  });

  it("marks the failed switch milestone without implying completion", () => {
    const progress = handoffPhaseProgress({
      status: "failed",
      phase: "starting_target",
      busy: false,
      stages: [
        { phase: "quiescing", label: "새 요청 차단" },
        { phase: "stopping_target", label: "기존 Target 종료" },
        { phase: "starting_target", label: "새 Target 시작" },
      ],
    });

    assert.deepEqual(progress.milestones.map(({ state }) => state), [
      "complete",
      "complete",
      "failed",
      "pending",
      "pending",
    ]);
    assert.equal(progress.context, "switch");
  });

  it("projects every stage after rollback in the previous-model context", () => {
    const stages = handoffStagePresentation({
      busy: true,
      stages: [
        { phase: "starting_target", label: "새 Target 시작", startedAt: "start-1" },
        { phase: "rolling_back", label: "이전 모델 복구", startedAt: "start-2" },
        { phase: "starting_worker", label: "새 모델 시작", startedAt: "start-3" },
        { phase: "verifying_manifest", label: "모델·프레임워크 검증", startedAt: "start-4" },
      ],
    });

    assert.deepEqual(stages.map(({ context, label, active }) => ({
      context,
      label,
      active,
    })), [
      { context: "switch", label: "새 Target 시작", active: false },
      { context: "recovery", label: "이전 모델 복구 준비", active: false },
      { context: "recovery", label: "이전 모델 시작", active: false },
      { context: "recovery", label: "이전 모델·프레임워크 검증", active: true },
    ]);
  });

  it("reuses keyed stage rows while updating, appending, reordering, and removing", () => {
    const container = fakeContainer();
    const rowsByKey = new Map();
    let created = 0;
    const options = {
      keyOf: (stage, index) => handoffStageKey("operation_4", stage, index),
      createRow: (key) => ({ key, parent: null, renders: 0, durationMs: null }),
      updateRow: (row, stage) => {
        row.renders += 1;
        row.durationMs = stage.durationMs;
        created = Math.max(created, rowsByKey.size);
      },
    };
    const firstStages = [
      { phase: "quiescing", startedAt: "start-1", durationMs: 1 },
      { phase: "stopping_target", startedAt: "start-2", durationMs: 2 },
    ];
    reconcileKeyedStageRows(container, rowsByKey, firstStages, options);
    const firstRow = container.children[0];
    const secondRow = container.children[1];

    reconcileKeyedStageRows(container, rowsByKey, [
      { ...firstStages[1], durationMs: 20 },
      { ...firstStages[0], durationMs: 10 },
      { phase: "starting_target", startedAt: "start-3", durationMs: 3 },
    ], options);

    assert.equal(container.children[0], secondRow);
    assert.equal(container.children[1], firstRow);
    assert.equal(firstRow.durationMs, 10);
    assert.equal(firstRow.renders, 2);
    assert.equal(rowsByKey.size, 3);
    assert.equal(created, 3);

    reconcileKeyedStageRows(container, rowsByKey, [
      { ...firstStages[0], durationMs: 11 },
    ], options);
    assert.deepEqual(container.children, [firstRow]);
    assert.equal(secondRow.parent, null);
    assert.equal(rowsByKey.size, 1);
  });

  it("follows only near the bottom and restores a manual stage anchor", () => {
    assert.equal(isNearTimelineBottom({
      scrollTop: 88,
      clientHeight: 100,
      scrollHeight: 200,
    }), true);
    assert.equal(isNearTimelineBottom({
      scrollTop: 87,
      clientHeight: 100,
      scrollHeight: 200,
    }), false);

    const container = {
      scrollTop: 55,
      children: [
        { dataset: { stageKey: "stage-1" }, offsetTop: 0, offsetHeight: 40 },
        { dataset: { stageKey: "stage-2" }, offsetTop: 40, offsetHeight: 40 },
        { dataset: { stageKey: "stage-3" }, offsetTop: 80, offsetHeight: 40 },
      ],
    };
    const anchor = captureTimelineAnchor(container);
    assert.deepEqual(anchor, {
      key: "stage-2",
      offsetPx: 15,
      successorKeys: ["stage-3"],
    });

    container.children[1].offsetTop = 48;
    assert.equal(restoreTimelineAnchor(container, anchor), true);
    assert.equal(container.scrollTop, 63);

    container.children.splice(1, 1);
    container.children[1].offsetTop = 52;
    assert.equal(restoreTimelineAnchor(container, anchor), true);
    assert.equal(container.scrollTop, 52);

    assert.deepEqual(nextTimelineViewport({
      operationId: "operation_5",
      stageKeys: ["stage-1", "stage-2"],
      followLatest: false,
      unseenCount: 1,
    }, {
      operationId: "operation_5",
      stageKeys: ["stage-1", "stage-2", "stage-3"],
    }), {
      operationId: "operation_5",
      stageKeys: ["stage-1", "stage-2", "stage-3"],
      operationChanged: false,
      followLatest: false,
      unseenCount: 2,
      newStageCount: 1,
      action: "anchor",
    });
    assert.deepEqual(nextTimelineViewport({
      operationId: "operation_5",
      stageKeys: ["stage-1", "stage-2"],
      followLatest: true,
      unseenCount: 0,
    }, {
      operationId: "operation_6",
      stageKeys: ["stage-a"],
    }), {
      operationId: "operation_6",
      stageKeys: ["stage-a"],
      operationChanged: true,
      followLatest: true,
      unseenCount: 0,
      newStageCount: 1,
      action: "bottom",
    });
  });

  it("retains operation and stage identity across consecutive polling renders", () => {
    const afterAppend = nextTimelineViewport({
      operationId: "operation_stable",
      stageKeys: ["stage-1"],
      followLatest: false,
      unseenCount: 0,
    }, {
      operationId: "operation_stable",
      stageKeys: ["stage-1", "stage-2"],
    });
    const afterDurationTick = nextTimelineViewport(afterAppend, {
      operationId: "operation_stable",
      stageKeys: ["stage-1", "stage-2"],
    });

    assert.equal(afterDurationTick.operationChanged, false);
    assert.equal(afterDurationTick.followLatest, false);
    assert.equal(afterDurationTick.unseenCount, 1);
    assert.equal(afterDurationTick.newStageCount, 0);
    assert.equal(afterDurationTick.action, "anchor");
  });

  it("anchors rows in scroll-container coordinates when the list is below the page top", () => {
    const containerTop = 400;
    const container = {
      scrollTop: 55,
      children: [],
      getBoundingClientRect: () => ({ top: containerTop }),
    };
    const row = (key, contentTop) => ({
      dataset: { stageKey: key },
      offsetTop: containerTop + contentTop,
      offsetHeight: 40,
      getBoundingClientRect: () => ({
        top: containerTop + contentTop - container.scrollTop,
      }),
    });
    container.children = [
      row("stage-1", 0),
      row("stage-2", 40),
      row("stage-3", 80),
    ];

    const anchor = captureTimelineAnchor(container);
    assert.deepEqual(anchor, {
      key: "stage-2",
      offsetPx: 15,
      successorKeys: ["stage-3"],
    });

    container.children = [row("stage-1", 0), row("stage-3", 52)];
    assert.equal(restoreTimelineAnchor(container, anchor), true);
    assert.equal(container.scrollTop, 52);
  });

  it("reports client poll freshness without treating model loading as a stall", () => {
    assert.deepEqual(handoffPollFreshness(null, 10_000, true), {
      state: "missing",
      text: "상태 수신 대기",
      ageMs: null,
    });
    assert.deepEqual(handoffPollFreshness(8_000, 10_000, true), {
      state: "fresh",
      text: "상태 수신 방금 전",
      ageMs: 2000,
    });
    assert.deepEqual(handoffPollFreshness(7_999, 10_000, true), {
      state: "delayed",
      text: "상태 업데이트 지연",
      ageMs: 2001,
    });
    assert.deepEqual(handoffPollFreshness(4_999, 10_000, true), {
      state: "stale",
      text: "마지막 상태 수신 5초 전",
      ageMs: 5001,
    });
    assert.deepEqual(handoffPollFreshness(4_000, 10_000, false), {
      state: "idle",
      text: "마지막 상태 수신 6초 전",
      ageMs: 6000,
    });
  });

  it("keeps legacy keys, duplicate rows, and missing anchors deterministic", () => {
    assert.equal(
      handoffStageKey(null, null, -1),
      JSON.stringify(["", "", "legacy-0"]),
    );
    assert.equal(
      handoffStageKey("operation_legacy", { phase: 7, startedAt: 8 }, 2),
      JSON.stringify(["operation_legacy", "", "legacy-2"]),
    );

    const container = fakeContainer();
    const rowsByKey = new Map();
    const options = {
      keyOf: () => "duplicate",
      createRow: (key) => ({ key, parent: null }),
      updateRow: () => {},
    };
    reconcileKeyedStageRows(container, rowsByKey, [{}, {}], options);
    const duplicateRows = [...container.children];
    reconcileKeyedStageRows(container, rowsByKey, [{}, {}], options);
    assert.equal(container.children[0], duplicateRows[0]);
    assert.equal(container.children[1], duplicateRows[1]);
    assert.deepEqual([...rowsByKey.keys()], ["duplicate", "duplicate#1"]);

    assert.equal(isNearTimelineBottom(null, -1), true);
    assert.equal(isNearTimelineBottom({
      scrollTop: Number.NaN,
      clientHeight: Number.NaN,
      scrollHeight: Number.NaN,
    }, 0), true);
    assert.equal(isNearTimelineBottom({
      scrollTop: 0,
      clientHeight: 0,
      scrollHeight: 13,
    }, Number.NaN), false);
    assert.equal(captureTimelineAnchor({
      scrollTop: 100,
      children: [{ dataset: {}, offsetTop: 0, offsetHeight: 20 }],
    }), null);
    assert.equal(captureTimelineAnchor({
      scrollTop: Number.NaN,
      children: [{ dataset: {}, offsetTop: 0, offsetHeight: 20 }],
    }), null);
    assert.deepEqual(captureTimelineAnchor({
      scrollTop: 0,
      children: [
        { dataset: { stageKey: "first" }, offsetTop: 0, offsetHeight: 20 },
        { offsetTop: 20, offsetHeight: 20 },
      ],
    }), {
      key: "first",
      offsetPx: 0,
      successorKeys: [],
    });

    const anchorContainer = {
      scrollTop: 3,
      children: [{ dataset: { stageKey: "first" }, offsetTop: 0, offsetHeight: 20 }],
    };
    assert.equal(restoreTimelineAnchor(anchorContainer, {
      key: "first",
      offsetPx: Number.NaN,
    }), true);
    assert.equal(anchorContainer.scrollTop, 0);
    const invalidScrollContainer = {
      scrollTop: Number.NaN,
      children: [{
        dataset: { stageKey: "first" },
        offsetTop: 7,
        offsetHeight: 20,
      }],
    };
    assert.equal(restoreTimelineAnchor(invalidScrollContainer, {
      key: "first",
      offsetPx: 0,
    }), true);
    assert.equal(invalidScrollContainer.scrollTop, 7);
    assert.equal(restoreTimelineAnchor({ scrollTop: 0, children: [] }, null), false);

    assert.deepEqual(nextTimelineViewport(null, null), {
      operationId: "",
      stageKeys: [],
      operationChanged: false,
      followLatest: true,
      unseenCount: 0,
      newStageCount: 0,
      action: "preserve",
    });
    assert.equal(nextTimelineViewport({
      operationId: "same",
      stageKeys: ["one"],
      followLatest: true,
    }, {
      operationId: "same",
      stageKeys: ["one", "two"],
    }).action, "bottom");
    assert.equal(nextTimelineViewport({
      operationId: "same",
      stageKeys: [],
      followLatest: false,
    }, {
      operationId: "same",
      stageKeys: ["one"],
    }).unseenCount, 1);
  });

  it("covers terminal, unknown-code, and recovery presentation fallbacks", () => {
    assert.deepEqual(handoffStagePresentation({
      busy: false,
      stages: [{}],
    }), [{
      phase: "",
      context: "switch",
      label: "단계 미기록",
      active: false,
    }]);
    assert.deepEqual(handoffOutcome(null), {
      state: "idle",
      label: "전환 대기",
      targetAvailable: true,
      error: null,
      rollback: null,
      announcementKey: "|idle|idle|true",
    });
    assert.deepEqual(handoffOutcome([]), handoffOutcome(null));
    assert.deepEqual(handoffOutcome({
      targetAvailable: false,
      transition: {
        operationId: "operation_complete",
        status: "succeeded",
        phase: "ready",
        errorCode: "provider_specific",
        rollbackCode: "not safe!",
      },
    }), {
      state: "complete",
      label: "전환 완료",
      targetAvailable: false,
      error: {
        code: "provider_specific",
        label: "보고된 전환 코드",
        text: "보고된 전환 코드 (provider_specific)",
      },
      rollback: null,
      announcementKey: "operation_complete|succeeded|ready|false",
    });
    assert.equal(handoffOutcome({
      transition: { status: "completed", phase: "", busy: false },
    }).state, "complete");
    assert.equal(handoffOutcome({
      transition: {
        status: "running",
        phase: "rollback",
        busy: true,
        errorCode: "",
      },
    }).state, "recovering");
    assert.equal(handoffOutcome({
      transition: {
        status: "running",
        phase: "starting_target",
        busy: true,
        errorCode: "target_transition_failed",
      },
    }).state, "recovering");
    assert.equal(handoffOutcome({
      transition: { status: "running", phase: "starting_target", busy: true },
    }).state, "busy");

    const terminal = handoffPhaseProgress({
      status: "succeeded",
      phase: "ready",
      busy: false,
      stages: [{ phase: "ready", label: "전환 완료", durationMs: -1 }],
    });
    assert.equal(terminal.milestones.every(({ state }) => state === "complete"), true);
    assert.equal(terminal.currentStageDurationMs, null);
    assert.equal(terminal.recoveryState, null);

    const empty = handoffPhaseProgress(null);
    assert.equal(empty.milestones.every(({ state }) => state === "pending"), true);
    assert.equal(empty.currentStageLabel, "전환 대기");
    assert.equal(empty.currentStageDurationMs, null);

    const recovered = handoffPhaseProgress({
      status: "failed_recovered",
      busy: false,
      stages: [
        { phase: "starting_target", label: "새 Target 시작" },
        { phase: "rollback", label: "이전 모델 복구" },
        { phase: "ready", label: "전환 준비" },
      ],
    });
    assert.equal(recovered.context, "recovery");
    assert.equal(recovered.currentStageLabel, "이전 모델 복구 완료");
    assert.equal(recovered.recoveryState, "complete");

    const unavailable = handoffPhaseProgress({
      status: "failed_unavailable",
      busy: false,
      stages: [
        { phase: "verifying_target", label: "새 Target 검증" },
        { phase: "rolling_back", label: "이전 모델 복구" },
        { phase: "provider_retry", label: "새 Provider 확인" },
      ],
    });
    assert.equal(unavailable.currentStageLabel, "이전 Provider 확인");
    assert.equal(unavailable.recoveryState, "failed");

    assert.equal(handoffPhaseProgress({
      status: "running",
      busy: false,
      stages: [
        { phase: "starting_target" },
        { phase: "rolling_back" },
        { phase: "provider_retry", label: "Provider 확인" },
      ],
    }).recoveryState, "pending");
    assert.equal(handoffPhaseProgress({
      status: "running",
      busy: true,
      stages: [
        { phase: "starting_target" },
        { phase: "rolling_back" },
        { phase: "provider_retry" },
      ],
    }).currentStageLabel, "provider_retry");
    assert.equal(handoffPhaseProgress({
      status: "running",
      busy: true,
      stages: [
        { phase: "starting_target" },
        { phase: "rolling_back" },
        {},
      ],
    }).currentStageLabel, "복구 상태 확인");
    assert.equal(handoffPhaseProgress({
      status: "succeeded",
      phase: "verifying_target",
      busy: false,
      stages: "legacy",
    }).milestones[3].state, "complete");

    assert.deepEqual(handoffPollFreshness(10_000, null, true), {
      state: "fresh",
      text: "상태 수신 방금 전",
      ageMs: 0,
    });
    assert.deepEqual(handoffPollFreshness(10_000, 9000, false), {
      state: "idle",
      text: "상태 수신 방금 전",
      ageMs: 0,
    });
  });
});
