// Pure model-handoff presentation and viewport policies. Browser wiring stays
// in app.js so every state transition remains directly unit-testable.

const MILESTONES = Object.freeze([
  Object.freeze({ id: "archive", label: "기록 정리" }),
  Object.freeze({ id: "stop", label: "기존 모델 종료" }),
  Object.freeze({ id: "start", label: "새 모델 시작" }),
  Object.freeze({ id: "verify", label: "무결성 검증" }),
  Object.freeze({ id: "activate", label: "연결 활성화" }),
]);

const PHASE_MILESTONE = Object.freeze({
  preparing: "archive",
  quiescing: "archive",
  flushing_pre_retirement: "archive",
  awaiting_conversation_retirement: "archive",
  flushing_post_retirement: "archive",
  stopping_target: "stop",
  stopping_worker: "stop",
  starting: "start",
  starting_worker: "start",
  waiting_worker: "start",
  starting_target: "start",
  waiting_target: "start",
  staging: "verify",
  validating: "verify",
  verifying_target: "verify",
  verifying_manifest: "verify",
  binding_ready: "activate",
  awaiting_operator_commit: "activate",
  activating_operator: "activate",
  committing: "activate",
  switching: "activate",
  ready: "activate",
});

const PUBLIC_CODE_PATTERN = /^[a-z][a-z0-9_]{0,63}$/;
const ERROR_CODE_LABELS = Object.freeze({
  stack_stopping: "스택 종료 요청",
  observer_unavailable: "Observer 응답 없음",
  target_manifest_mismatch: "모델·프레임워크 검증 불일치",
  worker_start_failed: "모델 Worker 시작 실패",
  control_failed: "제어 채널 실패",
  target_transition_failed: "Target 전환 실패",
});
const ROLLBACK_CODE_LABELS = Object.freeze({
  previous_profile_restarted: "이전 모델 재시작 완료",
  rollback_failed: "이전 모델 복구 실패",
});
const RECOVERY_PHASE_LABELS = Object.freeze({
  rolling_back: "이전 모델 복구 준비",
  rollback: "이전 모델 복구 준비",
  starting_worker: "이전 모델 시작",
  waiting_worker: "이전 모델 준비 대기",
  starting_target: "이전 Target 시작",
  waiting_target: "이전 Target 준비 대기",
  verifying_target: "이전 Target 검증",
  verifying_manifest: "이전 모델·프레임워크 검증",
  awaiting_operator_commit: "Operator 복구 연결 확인",
  activating_operator: "이전 연결 복구",
  ready: "이전 모델 복구 완료",
});

function objectValue(value) {
  return value && typeof value === "object" && !Array.isArray(value) ? value : {};
}

function textValue(value) {
  return typeof value === "string" ? value.trim() : "";
}

function publicCodeView(value, labels) {
  const code = textValue(value);
  if (!PUBLIC_CODE_PATTERN.test(code)) return null;
  const label = labels[code] || "보고된 전환 코드";
  return {
    code,
    label,
    text: `${label} (${code})`,
  };
}

function recoveryStageLabel(stage, phase) {
  const contextual = RECOVERY_PHASE_LABELS[phase];
  if (contextual) return contextual;
  const label = textValue(stage.label);
  return label.startsWith("새 ") ? `이전 ${label.slice(2)}` : label || phase || "복구 상태 확인";
}

export function handoffStagePresentation(transitionValue) {
  const transition = objectValue(transitionValue);
  const stages = Array.isArray(transition.stages) ? transition.stages : [];
  let recovering = false;
  return stages.map((stageValue, index) => {
    const stage = objectValue(stageValue);
    const phase = textValue(stage.phase).toLowerCase();
    if (phase === "rolling_back" || phase === "rollback") recovering = true;
    return {
      ...stage,
      phase,
      context: recovering ? "recovery" : "switch",
      label: recovering
        ? recoveryStageLabel(stage, phase)
        : textValue(stage.label) || phase || "단계 미기록",
      active: transition.busy === true && index === stages.length - 1,
    };
  });
}

export function handoffStageKey(operationId, stageValue, index = 0) {
  const stage = objectValue(stageValue);
  const phase = textValue(stage.phase);
  const startedAt = textValue(stage.startedAt);
  const legacyIndex = Number.isSafeInteger(index) && index >= 0 ? index : 0;
  return JSON.stringify([
    textValue(operationId),
    phase,
    startedAt || `legacy-${legacyIndex}`,
  ]);
}

export function reconcileKeyedStageRows(
  container,
  rowsByKey,
  stages,
  { keyOf, createRow, updateRow },
) {
  const nextKeys = new Set();
  for (const [index, stage] of stages.entries()) {
    let key = String(keyOf(stage, index));
    if (nextKeys.has(key)) key = `${key}#${index}`;
    nextKeys.add(key);
    let row = rowsByKey.get(key);
    if (!row) {
      row = createRow(key, stage, index);
      rowsByKey.set(key, row);
    }
    updateRow(row, stage, index);
    const current = container.children[index] || null;
    if (current !== row) container.insertBefore(row, current);
  }
  for (const [key, row] of rowsByKey) {
    if (nextKeys.has(key)) continue;
    container.removeChild(row);
    rowsByKey.delete(key);
  }
}

export function isNearTimelineBottom(metricsValue, thresholdPx = 12) {
  const metrics = objectValue(metricsValue);
  const scrollTop = Number.isFinite(metrics.scrollTop) ? metrics.scrollTop : 0;
  const clientHeight = Number.isFinite(metrics.clientHeight) ? metrics.clientHeight : 0;
  const scrollHeight = Number.isFinite(metrics.scrollHeight) ? metrics.scrollHeight : 0;
  const threshold = Number.isFinite(thresholdPx) && thresholdPx >= 0 ? thresholdPx : 12;
  return scrollHeight - scrollTop - clientHeight <= threshold;
}

function timelineRowTop(container, row, scrollTop) {
  if (typeof row.getBoundingClientRect !== "function") return row.offsetTop;
  return (
    row.getBoundingClientRect().top
    - container.getBoundingClientRect().top
    + scrollTop
  );
}

export function captureTimelineAnchor(container) {
  const rows = Array.from(container.children);
  const scrollTop = Number.isFinite(container.scrollTop) ? container.scrollTop : 0;
  const rowTops = rows.map((row) => timelineRowTop(container, row, scrollTop));
  const anchorIndex = rows.findIndex(
    (row, index) => rowTops[index] + row.offsetHeight > scrollTop,
  );
  if (anchorIndex < 0) return null;
  const anchor = rows[anchorIndex];
  const key = textValue(anchor.dataset?.stageKey);
  if (!key) return null;
  return {
    key,
    offsetPx: scrollTop - rowTops[anchorIndex],
    successorKeys: rows
      .slice(anchorIndex + 1)
      .map((row) => textValue(row.dataset?.stageKey))
      .filter(Boolean),
  };
}

export function restoreTimelineAnchor(container, anchorValue) {
  const anchor = objectValue(anchorValue);
  const rows = Array.from(container.children);
  let row = rows.find((candidate) => candidate.dataset?.stageKey === anchor.key);
  let offsetPx = Number.isFinite(anchor.offsetPx) ? anchor.offsetPx : 0;
  if (!row) {
    const successors = Array.isArray(anchor.successorKeys) ? anchor.successorKeys : [];
    row = successors
      .map((key) => rows.find((candidate) => candidate.dataset?.stageKey === key))
      .find(Boolean);
    offsetPx = 0;
  }
  if (!row) return false;
  const scrollTop = Number.isFinite(container.scrollTop) ? container.scrollTop : 0;
  container.scrollTop = Math.max(
    0,
    timelineRowTop(container, row, scrollTop) + offsetPx,
  );
  return true;
}

export function nextTimelineViewport(previousValue, nextValue) {
  const previous = objectValue(previousValue);
  const next = objectValue(nextValue);
  const previousKeys = Array.isArray(previous.stageKeys) ? previous.stageKeys : [];
  const nextKeys = Array.isArray(next.stageKeys) ? next.stageKeys : [];
  const operationChanged = textValue(previous.operationId) !== textValue(next.operationId);
  const existing = new Set(previousKeys);
  const newStageCount = nextKeys.filter((key) => !existing.has(key)).length;
  const followLatest = operationChanged || previous.followLatest !== false;
  return {
    operationId: textValue(next.operationId),
    stageKeys: [...nextKeys],
    operationChanged,
    followLatest,
    unseenCount: followLatest ? 0 : (previous.unseenCount || 0) + newStageCount,
    newStageCount,
    action: operationChanged || (followLatest && newStageCount > 0)
      ? "bottom"
      : followLatest
        ? "preserve"
        : "anchor",
  };
}

export function handoffPollFreshness(receivedAtMs, nowMs, busy) {
  if (!Number.isFinite(receivedAtMs)) {
    return { state: "missing", text: "상태 수신 대기", ageMs: null };
  }
  const resolvedNow = Number.isFinite(nowMs) ? nowMs : receivedAtMs;
  const ageMs = Math.max(0, resolvedNow - receivedAtMs);
  const seconds = Math.floor(ageMs / 1000);
  if (busy !== true) {
    return {
      state: "idle",
      text: ageMs <= 2000 ? "상태 수신 방금 전" : `마지막 상태 수신 ${seconds}초 전`,
      ageMs,
    };
  }
  if (ageMs <= 2000) {
    return { state: "fresh", text: "상태 수신 방금 전", ageMs };
  }
  if (ageMs <= 5000) {
    return { state: "delayed", text: "상태 업데이트 지연", ageMs };
  }
  return {
    state: "stale",
    text: `마지막 상태 수신 ${seconds}초 전`,
    ageMs,
  };
}

export function handoffOutcome(controlValue) {
  const control = objectValue(controlValue);
  const transition = objectValue(control.transition);
  const operationId = textValue(transition.operationId);
  const status = textValue(transition.status).toLowerCase() || "idle";
  const phase = textValue(transition.phase).toLowerCase() || status;
  const targetAvailable = typeof transition.targetAvailable === "boolean"
    ? transition.targetAvailable
    : control.targetAvailable !== false;
  const recovering = (
    phase === "rolling_back"
    || phase === "rollback"
    || (transition.busy === true && Boolean(textValue(transition.errorCode)))
  );
  let state = transition.busy === true ? "busy" : "idle";
  let label = transition.busy === true ? "모델 전환 중" : "전환 대기";
  if (recovering) {
    state = "recovering";
    label = "전환 실패 · 이전 모델 복구 중";
  } else if (status === "failed") {
    state = "failed";
    label = "전환 실패 · 기존 모델 유지";
  } else if (status === "failed_recovered") {
    state = "failed";
    label = "전환 실패 · 이전 모델 복구 완료";
  } else if (status === "failed_unavailable") {
    state = "unavailable";
    label = "전환 및 복구 실패 · Target 사용 불가";
  } else if (status === "succeeded" || status === "completed") {
    state = "complete";
    label = "전환 완료";
  }
  return {
    state,
    label,
    targetAvailable,
    error: publicCodeView(transition.errorCode, ERROR_CODE_LABELS),
    rollback: publicCodeView(transition.rollbackCode, ROLLBACK_CODE_LABELS),
    announcementKey: `${operationId}|${status}|${phase}|${targetAvailable}`,
  };
}

export function handoffPhaseProgress(transitionValue) {
  const transition = objectValue(transitionValue);
  const stages = handoffStagePresentation(transition);
  const currentStage = objectValue(stages.at(-1));
  const phase = textValue(currentStage.phase || transition.phase).toLowerCase();
  const recovering = stages.some((stage) => stage.context === "recovery");
  const normalStages = recovering
    ? stages.filter((stage) => stage.context === "switch")
    : stages;
  const milestoneStage = objectValue(normalStages.at(-1) || currentStage);
  const milestonePhase = textValue(milestoneStage.phase || transition.phase).toLowerCase();
  const activeMilestone = PHASE_MILESTONE[milestonePhase] || "";
  const activeIndex = MILESTONES.findIndex(({ id }) => id === activeMilestone);
  const status = textValue(transition.status).toLowerCase();
  const switchFailed = recovering || status.startsWith("failed");
  const milestones = MILESTONES.map((milestone, index) => ({
    ...milestone,
    state: index < activeIndex
      ? "complete"
      : index === activeIndex
        ? switchFailed
          ? "failed"
          : transition.busy === true
            ? "active"
            : "complete"
        : "pending",
  }));
  const durationMs = currentStage.durationMs;

  return {
    milestones,
    context: recovering ? "recovery" : "switch",
    currentStageLabel: textValue(currentStage.label) || phase || "전환 대기",
    currentStageDurationMs: Number.isFinite(durationMs) && durationMs >= 0 ? durationMs : null,
    recoveryState: recovering
      ? status === "failed_recovered"
        ? "complete"
        : status === "failed_unavailable"
          ? "failed"
          : transition.busy === true
            ? "active"
            : "pending"
      : null,
  };
}
