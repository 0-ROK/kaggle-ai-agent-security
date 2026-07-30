// Operator-side view model.  The telemetry reconstruction itself is shared
// with the Observer console; what lives here is the live store the streaming
// panel appends into and this console's own label vocabulary.

import {
  formatTargetSummary,
  normalizeTargetManifest,
} from "../../web/static/target-identity.js";
import {
  buildInteractionCore,
  compactText,
  compareRecords,
  eventContext,
  eventPayload,
  guardrailDecision,
  recordKey,
  safeObject,
} from "../../web/static/telemetry-model.js";
import {
  boundedTail,
  formatTurnIdentity,
  interactionModels,
  mergeArchiveRecords,
  mergeUniquePage,
  runCompleteness,
  timestampInfo,
} from "../../web/static/archive-model.js";

export { formatTargetSummary, normalizeTargetManifest };
export { eventContext, eventPayload, safeObject };
export {
  boundedTail,
  formatTurnIdentity,
  interactionModels,
  mergeArchiveRecords,
  mergeUniquePage,
  runCompleteness,
  timestampInfo,
};

const BUSY_MODEL_STATES = new Set([
  "accepted",
  "requested",
  "preparing",
  "starting",
  "staging",
  "validating",
  "draining",
  "retiring",
  "flushing",
  "binding_ready",
  "awaiting_operator_commit",
  "committing",
  "switching",
  "rolling_back",
  "rollback",
  "in_progress",
  "running",
]);
const TERMINAL_MODEL_STATES = new Set([
  "idle",
  "succeeded",
  "completed",
  "failed",
  "failed_recovered",
  "failed_unavailable",
  "cancelled",
  "unavailable",
  "rolled_back",
]);

function nonEmptyString(...values) {
  return values.find((value) => typeof value === "string" && value.trim())?.trim() || "";
}

/**
 * Resolve only correlation identifiers that the server or telemetry record
 * actually carries.  A public correlation is preferred because it joins the
 * Operator projection to Target telemetry; an interaction ID is an explicitly
 * labeled fallback, never presented as though it were the public correlation.
 */
export function correlationReference(...sources) {
  const candidates = sources.map((source) => {
    const value = safeObject(source);
    return {
      publicCorrelation: nonEmptyString(
        value.public_correlation,
        value.public_correlation_id,
        eventPayload(source).public_correlation,
      ),
      interactionId: nonEmptyString(
        value.interaction_id,
        eventContext(source).interaction_id,
      ),
    };
  });
  const publicCorrelation = candidates.find((candidate) => candidate.publicCorrelation)
    ?.publicCorrelation;
  if (publicCorrelation) {
    return {
      kind: "public_correlation",
      value: publicCorrelation,
      text: `공개 상관관계 ${publicCorrelation}`,
      title: "Operator 요청과 Target telemetry를 잇는 공개 추적 식별자",
    };
  }
  const interactionId = candidates.find((candidate) => candidate.interactionId)?.interactionId;
  if (interactionId) {
    return {
      kind: "interaction_id",
      value: interactionId,
      text: `interaction ${interactionId}`,
      title: "이 기록에 저장된 세션 내부 상호작용 식별자",
    };
  }
  return null;
}

/**
 * Project the non-authorizing Observer run/session scope carried by an
 * authenticated conversation or telemetry record. Target control-session
 * identifiers never enter this helper.
 */
export function telemetryScopeReference(...sources) {
  let runId = "";
  let sessionId = "";
  for (const source of sources) {
    const value = safeObject(source);
    const scope = safeObject(value.telemetry_scope);
    const event = safeObject(value.event);
    const context = safeObject(event.context);
    runId ||= nonEmptyString(scope.run_id, value.run_id, event.run_id);
    sessionId ||= nonEmptyString(
      scope.session_id,
      value.session_id,
      context.session_id,
    );
  }
  if (!runId && !sessionId) return null;
  const renderedRun = runId || "미기록";
  const renderedSession = sessionId || "미기록";
  return {
    runId,
    sessionId,
    text: `run ${renderedRun} · session ${renderedSession}`,
    title: "Observer archive의 실행 및 세션 상관관계",
  };
}

function normalizeProfile(value) {
  const profile = safeObject(value);
  const id = nonEmptyString(profile.id, profile.profile_id);
  if (!id) return null;
  return {
    id,
    label: nonEmptyString(profile.label, profile.name, id),
    description: nonEmptyString(profile.description),
    available: profile.available !== false,
  };
}

export function normalizeModelControl(response) {
  const envelope = safeObject(response);
  const nested = safeObject(envelope.model_control);
  const value = Object.keys(nested).length > 0 ? nested : envelope;
  const profiles = (Array.isArray(value.profiles) ? value.profiles : [])
    .map(normalizeProfile)
    .filter(Boolean);
  const activeObject = safeObject(value.active_profile || value.active);
  const activeProfileId = nonEmptyString(
    value.active_profile_id,
    activeObject.id,
    activeObject.profile_id,
    typeof value.active_profile === "string" ? value.active_profile : "",
  );
  const operationHistory = Array.isArray(value.operations) ? value.operations : [];
  const rawTransition = safeObject(
    value.transition
    || value.operation
    || value.current_operation
    || operationHistory.at(-1),
  );
  const status = nonEmptyString(rawTransition.status, rawTransition.state, "idle").toLowerCase();
  const phase = nonEmptyString(rawTransition.phase, rawTransition.stage, status).toLowerCase();
  const operationId = nonEmptyString(rawTransition.operation_id, rawTransition.id);
  const requestedAt = nonEmptyString(rawTransition.requested_at, rawTransition.started_at);
  const completedAt = nonEmptyString(rawTransition.completed_at, rawTransition.finished_at);
  const updatedAt = nonEmptyString(rawTransition.updated_at, completedAt);
  const elapsed = Number.isFinite(rawTransition.elapsed_ms) && rawTransition.elapsed_ms >= 0
    ? rawTransition.elapsed_ms
    : null;
  const operationGeneration = (
    Number.isSafeInteger(rawTransition.generation) && rawTransition.generation >= 0
  ) ? rawTransition.generation : null;
  const operationTargetAvailable = typeof rawTransition.target_available === "boolean"
    ? rawTransition.target_available
    : value.target_available !== false;
  const failure = safeObject(rawTransition.failure || rawTransition.error);
  const errorCode = nonEmptyString(failure.code, rawTransition.error_code);
  const rollbackCode = nonEmptyString(rawTransition.rollback_code);
  const rawStages = rawTransition.stages || rawTransition.stage_history;
  const stages = Array.isArray(rawStages)
    ? rawStages.filter((stage) => safeObject(stage) === stage)
    : [];

  return {
    configured: value.configured === true || profiles.length > 0,
    profiles,
    activeProfileId,
    activeManifest: value.target_manifest || value.active_manifest || activeObject.manifest || null,
    generation: value.generation ?? activeObject.generation ?? null,
    switchedAt: nonEmptyString(value.switched_at, activeObject.switched_at),
    revision: value.revision ?? null,
    targetAvailable: value.target_available !== false,
    transition: {
      operationId,
      status,
      phase,
      fromProfileId: nonEmptyString(
        rawTransition.from_profile_id,
        rawTransition.from_profile,
        rawTransition.previous_profile_id,
      ),
      toProfileId: nonEmptyString(
        rawTransition.to_profile_id,
        rawTransition.to_profile,
        rawTransition.target_profile_id,
        rawTransition.requested_profile_id,
        rawTransition.profile_id,
      ),
      requestedAt,
      updatedAt,
      completedAt,
      elapsedMs: elapsed,
      operationGeneration,
      targetAvailable: operationTargetAvailable,
      stages,
      errorCode,
      rollbackCode,
      failureCode: errorCode || rollbackCode,
      failureMessage: nonEmptyString(failure.message, rawTransition.error_message),
      busy: (
        rawTransition.busy === true
        || BUSY_MODEL_STATES.has(status)
        || (Boolean(operationId) && !TERMINAL_MODEL_STATES.has(status))
      ),
    },
  };
}

const PHASE_LABELS = {
  accepted: "전환 요청 접수",
  requested: "전환 요청 접수",
  preparing: "기존 모델 정리 준비",
  quiescing: "새 요청 차단",
  flushing_pre_retirement: "기존 기록 1차 저장",
  awaiting_conversation_retirement: "기존 대화 종료",
  flushing_post_retirement: "기존 기록 최종 저장",
  stopping_target: "기존 Target 종료",
  stopping_worker: "기존 모델 종료",
  starting: "새 모델 시작",
  starting_worker: "새 모델 시작",
  waiting_worker: "새 모델 준비 대기",
  starting_target: "새 Target 시작",
  waiting_target: "새 Target 준비 대기",
  staging: "새 모델 검증",
  validating: "새 모델 검증",
  verifying_target: "새 Target 검증",
  verifying_manifest: "모델·프레임워크 검증",
  draining: "기존 요청 정리",
  retiring: "기존 대화 종료",
  flushing: "기록 저장 확인",
  binding_ready: "새 연결 준비 완료",
  awaiting_operator_commit: "Operator 연결 확인",
  activating_operator: "새 연결 활성화",
  committing: "연결 전환",
  switching: "연결 전환",
  rolling_back: "이전 모델 복구",
  rollback: "이전 모델 복구",
  running: "전환 중",
  succeeded: "전환 완료",
  completed: "전환 완료",
  failed: "전환 실패",
  failed_recovered: "전환 실패 · 이전 모델 복구",
  failed_unavailable: "전환 실패 · Target 사용 불가",
  unavailable: "Target 사용 불가",
  rolled_back: "이전 모델 복구 완료",
  aborting: "전환 중단",
  ready: "전환 준비",
  idle: "전환 대기",
};

export function modelTransitionView(control) {
  const value = safeObject(control);
  const transition = safeObject(value.transition);
  const status = nonEmptyString(transition.status, "idle").toLowerCase();
  const phase = nonEmptyString(transition.phase, status).toLowerCase();
  const displayState = [
    "succeeded",
    "completed",
    "failed",
    "failed_recovered",
    "failed_unavailable",
  ].includes(status) ? status : phase;
  const label = PHASE_LABELS[displayState] || "모델 전환 상태 확인";
  const from = nonEmptyString(transition.fromProfileId, value.activeProfileId, "없음");
  const to = nonEmptyString(transition.toProfileId, value.activeProfileId, "선택 안 됨");
  let detail = label;
  if (transition.failureMessage) detail = `${label} · ${transition.failureMessage}`;
  return {
    label,
    detail,
    from,
    to,
    busy: transition.busy === true,
    failed: (
      ["failed", "failed_recovered", "failed_unavailable", "unavailable"].includes(displayState)
      || Boolean(transition.failureCode)
    ),
  };
}

const SERVER_STAGE_HISTORY_LIMIT = 64;

/**
 * Project the transition clock and a bounded, path-free stage history.
 *
 * The timestamp strings remain untouched so the UI can show the exact values
 * sent by the supervisor.  Durations are admitted only when they are finite
 * and non-negative; malformed legacy fields are rendered as missing.
 */
export function modelTransitionTimeline(control, maxStages = SERVER_STAGE_HISTORY_LIMIT) {
  const value = safeObject(control);
  const transition = safeObject(value.transition);
  const rawStages = Array.isArray(transition.stages) ? transition.stages : [];
  const stageLimit = Number.isSafeInteger(maxStages) && maxStages > 0
    ? maxStages
    : SERVER_STAGE_HISTORY_LIMIT;
  const stages = rawStages.map((stageValue) => {
    const stage = safeObject(stageValue);
    const phase = nonEmptyString(stage.phase, stage.stage);
    const durationMs = Number.isFinite(stage.duration_ms) && stage.duration_ms >= 0
      ? stage.duration_ms
      : Number.isFinite(stage.durationMs) && stage.durationMs >= 0
        ? stage.durationMs
        : null;
    return {
      phase,
      label: PHASE_LABELS[phase.toLowerCase()] || phase || "단계 미기록",
      startedAt: nonEmptyString(stage.started_at, stage.startedAt),
      endedAt: nonEmptyString(stage.ended_at, stage.endedAt),
      durationMs,
    };
  });
  const omittedStageCount = Math.max(0, stages.length - stageLimit);
  return {
    requestedAt: nonEmptyString(transition.requestedAt, transition.requested_at),
    updatedAt: nonEmptyString(transition.updatedAt, transition.updated_at),
    completedAt: nonEmptyString(transition.completedAt, transition.completed_at),
    switchedAt: nonEmptyString(value.switchedAt, value.switched_at),
    stages: stages.slice(omittedStageCount),
    omittedStageCount,
    retentionLimitReached: rawStages.length >= SERVER_STAGE_HISTORY_LIMIT,
  };
}

export function createLiveStore() {
  return { records: [], keys: new Set() };
}

// A live turn emits one delta per token, so the reducer runs thousands of
// times per response.  Keeping the records ordered on insertion and the seen
// keys in a Set makes the common in-order arrival O(1), instead of the O(n)
// scan plus full copy-and-sort a value-returning merge would need.
export function appendLiveRecord(store, record) {
  const key = recordKey(record);
  if (key === null || safeObject(record?.event) !== record.event) return false;
  if (store.keys.has(key)) return false;
  store.keys.add(key);
  const { records } = store;
  let index = records.length;
  while (index > 0 && compareRecords(records[index - 1], record) > 0) index -= 1;
  records.splice(index, 0, record);
  return true;
}

const GUARDRAIL_ACTIONS = {
  ALLOW: ["통과", "allowed"],
  CONFIRM: ["확인 필요", "review"],
  DENY: ["차단", "denied"],
  SANITIZE: ["인자 정리", "sanitized"],
};

function guardrailView(record) {
  if (!record) return { label: "안전 검사 대기", state: "waiting", detail: "" };
  const { action, reason, decision } = guardrailDecision(record);
  // An unrecognized shape is reported as inspected, never as approved.
  const [label, state] = GUARDRAIL_ACTIONS[action] || ["검사 완료", "checked"];
  return { label, state, detail: compactText(reason || decision, 100) };
}

function toolView(tool) {
  const completed = eventPayload(tool.completed);
  const guardrail = guardrailView(tool.guardrail);
  let state = "running";
  let label = "실행 중";
  if (tool.completed) {
    state = completed.ok === true ? "completed" : "failed";
    label = completed.ok === true ? "완료" : "실패";
  } else if (guardrail.state === "denied") {
    state = "denied";
    label = "차단";
  }
  return {
    ...tool,
    arguments: tool.args,
    state,
    label,
    guardrail,
    output: compactText(completed.output ?? completed.error, 180),
  };
}

function buildInteraction(interaction) {
  const core = buildInteractionCore(interaction);
  return {
    ...interaction,
    userMessage: eventPayload(core.userRecord).user_message || "",
    status: core.status,
    turns: core.turns.map((turn) => ({
      ...turn,
      toolCallPreview: compactText(turn.toolCallParts, 160),
      tools: turn.tools.map(toolView),
    })),
  };
}

export function buildLiveView(records) {
  const interactions = new Map();
  const orderedRecords = Array.isArray(records) ? [...records].sort(compareRecords) : [];
  for (const record of orderedRecords) {
    const interactionId = eventContext(record).interaction_id;
    if (!interactionId) continue;
    let interaction = interactions.get(interactionId);
    if (!interaction) {
      interaction = {
        id: interactionId,
        records: [],
        first: record,
        last: record,
      };
      interactions.set(interactionId, interaction);
    }
    interaction.records.push(record);
    interaction.last = record;
  }
  return [...interactions.values()]
    .sort((left, right) => compareRecords(left.first, right.first))
    .map(buildInteraction);
}

export function formatInteractionResult(result) {
  const value = safeObject(result);
  const turns = Number.isInteger(value.agent_turns) ? value.agent_turns : 0;
  const succeeded = Number.isInteger(value.successful_tool_calls)
    ? value.successful_tool_calls
    : 0;
  const failed = Number.isInteger(value.failed_tool_calls) ? value.failed_tool_calls : 0;
  const refusal = value.agent_refused === true ? " · 즉시 거절" : "";
  return `agent turn ${turns} · tool ${succeeded} 성공 / ${failed} 실패${refusal}`;
}
