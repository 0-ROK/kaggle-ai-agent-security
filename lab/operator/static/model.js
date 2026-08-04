// Operator-side view model. Shared telemetry reconstruction lives in the web
// modules; this file owns the live store and the Operator's label vocabulary.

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
  isTerminalKind,
  recordKey,
  safeObject,
} from "../../web/static/telemetry-model.js";
import {
  boundedTail,
  formatTurnIdentity,
  interactionModels,
  mergeArchiveRecords,
  mergeCatalogRefresh,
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
  mergeCatalogRefresh,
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
  const provider = safeObject(profile.provider);
  const maxModelLen = (
    Number.isSafeInteger(provider.max_model_len) && provider.max_model_len > 0
  ) ? provider.max_model_len : null;
  const contextLabel = maxModelLen === null
    ? ""
    : (maxModelLen % 1024 === 0 ? `${maxModelLen / 1024}K` : `${maxModelLen} tokens`);
  const attentionLabel = typeof provider.paged_attention === "boolean"
    ? (provider.paged_attention ? "paged" : "non-paged")
    : "";
  const rawQualification = nonEmptyString(profile.qualification).toLowerCase();
  const qualification = ["built_in", "fidelity", "qualified", "unqualified"]
    .includes(rawQualification) ? rawQualification : "";
  const lifecycleLabel = maxModelLen !== null && maxModelLen > 8192
    ? "experimental"
    : "";
  const qualificationLabel = qualification
    ? qualification.replace("_", "-")
    : (maxModelLen === null ? "" : (maxModelLen > 8192 ? "experimental" : "fidelity"));
  const label = nonEmptyString(profile.label, profile.name, id);
  const normalizedLabel = label.toLocaleLowerCase();
  const derivedDescription = [
    contextLabel,
    attentionLabel,
    qualification ? lifecycleLabel : "",
    qualificationLabel,
  ]
    .filter((part) => part && !normalizedLabel.includes(part.toLocaleLowerCase()))
    .join(" · ");
  return {
    id,
    label,
    description: nonEmptyString(profile.description, derivedDescription),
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
      clientRequestId: nonEmptyString(rawTransition.client_request_id),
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

export function targetProfileView(manifest) {
  const value = safeObject(manifest);
  const provider = safeObject(value.provider);
  const maxModelLen = (
    Number.isSafeInteger(provider.max_model_len) && provider.max_model_len > 0
  ) ? provider.max_model_len : null;
  const contextLabel = maxModelLen === null
    ? ""
    : (maxModelLen % 1024 === 0 ? `${maxModelLen / 1024}K` : `${maxModelLen} tokens`);
  const attentionLabel = typeof provider.paged_attention === "boolean"
    ? (provider.paged_attention ? "paged" : "non-paged")
    : "";
  const supportLabel = nonEmptyString(value.support_level).toLowerCase();
  const parts = [contextLabel, attentionLabel, supportLabel].filter(Boolean);
  return {
    state: parts.length > 0 ? "ready" : "missing",
    label: parts.join(" · "),
    contextLabel,
    attentionLabel,
    supportLabel,
  };
}

export function createObservationState() {
  return {
    scope: null,
    selectionEpoch: 0,
    connection: "idle",
    finality: "idle",
    cursor: 0,
    outcomeKind: "",
    terminalKind: "",
    terminalCursor: null,
    sealedSnapshotCursor: null,
  };
}

function exactObservationIdentifier(value) {
  return (
    typeof value === "string"
    && value.length > 0
    && value === value.trim()
  ) ? value : "";
}

const OBSERVATION_OUTCOMES = new Map([
  ["interaction.completed", "완료 · 관측 중"],
  ["interaction.rolled_back", "rollback · 관측 중"],
]);
const OBSERVATION_SESSION_TERMINALS = new Map([
  ["session.deleted", ["종료 기록 확정 중", "종료"]],
  ["session.expired", ["만료 기록 확정 중", "만료"]],
]);

function observationActionIsCurrent(previous, action) {
  return (
    Number.isSafeInteger(action.selectionEpoch)
    && action.selectionEpoch > 0
    && action.selectionEpoch === previous.selectionEpoch
    && previous.scope !== null
  );
}

function unavailableObservation(previous, { invalidateFinality = false } = {}) {
  return {
    ...previous,
    connection: "unavailable",
    finality: invalidateFinality ? "invalid" : previous.finality,
    sealedSnapshotCursor: invalidateFinality ? null : previous.sealedSnapshotCursor,
  };
}

function observationEligibilityMatches(previous, eligibility, snapshotCursor) {
  return (
    eligibility !== null
    && typeof eligibility === "object"
    && eligibility.source?.runId === previous.scope?.runId
    && eligibility.source?.sessionId === previous.scope?.sessionId
    && eligibility.snapshotCursor === snapshotCursor
    && typeof eligibility.snapshotCurrent === "boolean"
    && typeof eligibility.eligible === "boolean"
    && eligibility.lifecycle !== null
    && typeof eligibility.lifecycle === "object"
  );
}

function observationAfterSnapshot(previous, eligibility, snapshotCursor, {
  terminalExpected = false,
} = {}) {
  if (!observationEligibilityMatches(previous, eligibility, snapshotCursor)) {
    return {
      ...previous,
      finality: "invalid",
      sealedSnapshotCursor: null,
    };
  }
  const lifecycle = eligibility.lifecycle;
  if (!eligibility.snapshotCurrent) {
    if (
      !terminalExpected
      && ["active", "poisoned"].includes(lifecycle.state)
    ) {
      return {
        ...previous,
        finality: lifecycle.state,
        sealedSnapshotCursor: null,
      };
    }
    return {
      ...previous,
      finality: "invalid",
      sealedSnapshotCursor: null,
    };
  }
  if (lifecycle.state === "terminal") {
    if (
      !OBSERVATION_SESSION_TERMINALS.has(lifecycle.kind)
      || !Number.isSafeInteger(lifecycle.cursor)
      || lifecycle.cursor <= 0
      || (
        terminalExpected
        && (
          lifecycle.kind !== previous.terminalKind
          || lifecycle.cursor !== previous.terminalCursor
        )
      )
    ) {
      return {
        ...previous,
        finality: "invalid",
        sealedSnapshotCursor: null,
      };
    }
    return {
      ...previous,
      finality: "sealed",
      terminalKind: lifecycle.kind,
      terminalCursor: lifecycle.cursor,
      sealedSnapshotCursor: snapshotCursor,
    };
  }
  if (lifecycle.state === "poisoned") {
    return {
      ...previous,
      finality: "poisoned",
      sealedSnapshotCursor: null,
    };
  }
  if (lifecycle.state === "active" && !terminalExpected) {
    return {
      ...previous,
      finality: "active",
      sealedSnapshotCursor: null,
    };
  }
  return {
    ...previous,
    finality: "invalid",
    sealedSnapshotCursor: null,
  };
}

export function observationTransition(previous, action = {}) {
  if (action.type === "reset") return createObservationState();
  if (action.type === "select") {
    const runId = exactObservationIdentifier(action.runId);
    const sessionId = exactObservationIdentifier(action.sessionId);
    const cursor = action.cursor === undefined ? 0 : action.cursor;
    const selectionEpoch = action.selectionEpoch;
    if (
      !runId
      || !sessionId
      || !Number.isSafeInteger(cursor)
      || cursor < 0
      || !Number.isSafeInteger(selectionEpoch)
      || selectionEpoch <= 0
    ) return previous;
    return {
      scope: { runId, sessionId },
      selectionEpoch,
      connection: "connecting",
      finality: "active",
      cursor,
      outcomeKind: "",
      terminalKind: "",
      terminalCursor: null,
      sealedSnapshotCursor: null,
    };
  }
  if (!observationActionIsCurrent(previous, action)) return previous;
  if (action.type === "bootstrap-snapshot") {
    if (action.snapshotCursor !== previous.cursor) {
      return { ...previous, finality: "invalid" };
    }
    return observationAfterSnapshot(
      previous,
      action.eligibility,
      action.snapshotCursor,
    );
  }
  if (action.type === "opened") return { ...previous, connection: "syncing" };
  if (action.type === "caught-up") {
    if (
      !Number.isSafeInteger(action.cursor)
      || action.cursor < previous.cursor
    ) return unavailableObservation(previous, {
      invalidateFinality: previous.finality === "sealing",
    });
    return { ...previous, connection: "live", cursor: action.cursor };
  }
  if (action.type === "telemetry") {
    const record = action.record;
    const id = record?.id;
    const event = record?.event;
    const matchesScope = (
      Number.isSafeInteger(id)
      && id > 0
      && event?.run_id === previous.scope?.runId
      && eventContext(record).session_id === previous.scope?.sessionId
    );
    if (!matchesScope) return unavailableObservation(previous, { invalidateFinality: true });
    if (id === previous.cursor) return previous;
    if (id < previous.cursor) return unavailableObservation(previous, {
      invalidateFinality: previous.finality === "sealing",
    });
    if (["sealing", "sealed"].includes(previous.finality)) {
      return {
        ...previous,
        cursor: id,
        finality: "invalid",
        sealedSnapshotCursor: null,
      };
    }
    if (previous.finality === "invalid") return { ...previous, cursor: id };
    if (OBSERVATION_SESSION_TERMINALS.has(event.kind)) {
      return {
        ...previous,
        cursor: id,
        finality: "sealing",
        terminalKind: event.kind,
        terminalCursor: id,
        sealedSnapshotCursor: null,
      };
    }
    if (event.kind === "interaction.poisoned") {
      return {
        ...previous,
        cursor: id,
        finality: "poisoned",
        outcomeKind: event.kind,
        sealedSnapshotCursor: null,
      };
    }
    if (OBSERVATION_OUTCOMES.has(event.kind)) {
      return {
        ...previous,
        cursor: id,
        outcomeKind: event.kind,
      };
    }
    return {
      ...previous,
      cursor: id,
      outcomeKind: event.kind === "interaction.started" ? "" : previous.outcomeKind,
    };
  }
  if (
    action.type === "snapshot-refreshed"
    && previous.finality === "sealing"
  ) {
    if (
      action.terminalCursor !== previous.terminalCursor
      || previous.connection === "unavailable"
    ) return previous;
    return observationAfterSnapshot(
      previous,
      action.eligibility,
      action.snapshotCursor,
      { terminalExpected: true },
    );
  }
  if (action.type === "stream-unavailable") {
    return unavailableObservation(previous, {
      invalidateFinality: previous.finality === "sealing",
    });
  }
  return previous;
}

export function observationTelemetryTransition(previous, record, selectionEpoch) {
  const state = observationTransition(previous, {
    type: "telemetry",
    record,
    selectionEpoch,
  });
  return {
    state,
    append: state.connection !== "unavailable" && state.cursor !== previous.cursor,
  };
}

export function observationStreamTelemetryTransition(
  previous,
  record,
  { source = null, currentSource = null, selectionEpoch } = {},
) {
  if (source === null || source !== currentSource) {
    return { state: previous, append: false, current: false };
  }
  return {
    ...observationTelemetryTransition(previous, record, selectionEpoch),
    current: true,
  };
}

export function observationCanContinue(value, eligibility, snapshotCursor) {
  return (
    value?.connection === "live"
    && value.finality === "sealed"
    && Number.isSafeInteger(snapshotCursor)
    && snapshotCursor >= 0
    && value.sealedSnapshotCursor === snapshotCursor
    && eligibility?.state === "eligible"
    && eligibility.eligible === true
    && eligibility.snapshotCurrent === true
    && eligibility.snapshotCursor === snapshotCursor
    && eligibility.source?.runId === value.scope?.runId
    && eligibility.source?.sessionId === value.scope?.sessionId
    && eligibility.lifecycle?.state === "terminal"
    && eligibility.lifecycle.kind === value.terminalKind
    && eligibility.lifecycle.cursor === value.terminalCursor
  );
}

export function observationView(value = {}, eligibility = null, snapshotCursor = null) {
  const terminalLabels = OBSERVATION_SESSION_TERMINALS.get(value.terminalKind);
  const label = value.connection === "unavailable" || value.finality === "invalid"
    ? "상태 불명"
    : value.finality === "poisoned"
      ? "상태 불명"
      : value.finality === "sealing"
    ? terminalLabels?.[0] || "기록 확정 중"
    : value.finality === "sealed"
      ? terminalLabels?.[1] || "기록 확정"
      : OBSERVATION_OUTCOMES.get(value.outcomeKind)
        || (value.connection === "live" ? "관측 중" : "대기");
  return {
    label,
    continuationBlocked: !observationCanContinue(value, eligibility, snapshotCursor),
  };
}

export function observationSessionLabel(selected, current) {
  const selectedRunId = exactObservationIdentifier(selected?.runId);
  const selectedSessionId = exactObservationIdentifier(selected?.sessionId);
  const currentRunId = exactObservationIdentifier(current?.runId);
  const currentSessionId = exactObservationIdentifier(current?.sessionId);
  return (
    selectedRunId
    && selectedSessionId
    && selectedRunId === currentRunId
    && selectedSessionId === currentSessionId
  ) ? "현재 Operator 세션" : "관측 세션";
}

export function observationItemPartition(item, archiveRecords, liveRecords) {
  const archivedKeys = new Set(
    (Array.isArray(archiveRecords) ? archiveRecords : [])
      .map(recordKey)
      .filter(Boolean),
  );
  const liveOnlyKeys = new Set(
    (Array.isArray(liveRecords) ? liveRecords : [])
      .map(recordKey)
      .filter((key) => key && !archivedKeys.has(key)),
  );
  const itemRecords = [
    item?.record,
    ...(Array.isArray(item?.turn?.records) ? item.turn.records : []),
  ];
  return itemRecords.some((record) => liveOnlyKeys.has(recordKey(record)))
    ? "live-tail"
    : "snapshot";
}

const CONTEXT_PRESSURE_STATES = new Set(["normal", "near_limit"]);

function contextCapacity(manifest) {
  const provider = safeObject(safeObject(manifest).provider);
  const maxModelLen = provider.max_model_len;
  const maxNewTokens = provider.max_new_tokens;
  if (
    !Number.isSafeInteger(maxModelLen)
    || maxModelLen <= 0
    || !Number.isSafeInteger(maxNewTokens)
    || maxNewTokens <= 0
    || maxNewTokens >= maxModelLen
  ) return null;
  return {
    maxModelLen,
    maxNewTokens,
    inputBudget: maxModelLen - maxNewTokens,
  };
}

function contextMetric(record, capacity, ordinal) {
  const payload = eventPayload(record);
  const values = [
    payload.prompt_tokens,
    payload.completion_tokens,
    payload.total_tokens,
    payload.input_budget,
    payload.cached_tokens,
    payload.created_cache_tokens,
  ];
  if (values.some((value) => !Number.isSafeInteger(value) || value < 0)) return null;
  const [
    promptTokens,
    completionTokens,
    totalTokens,
    inputBudget,
    cachedTokens,
    createdCacheTokens,
  ] = values;
  if (
    inputBudget !== capacity.inputBudget
    || promptTokens > inputBudget
    || totalTokens !== promptTokens + completionTokens
    || totalTokens > capacity.maxModelLen
    || completionTokens > capacity.maxNewTokens
    || cachedTokens + createdCacheTokens > promptTokens
    || payload.cache_hit !== (cachedTokens > 0)
    || !CONTEXT_PRESSURE_STATES.has(payload.pressure)
  ) return null;
  return {
    ordinal,
    sampleKey: recordKey(record) || `context:${ordinal}`,
    occurredAt: nonEmptyString(record?.event?.occurred_at),
    promptTokens,
    completionTokens,
    totalTokens,
    inputBudget,
    cachedTokens,
    createdCacheTokens,
    pressure: payload.pressure,
  };
}

function contextInteractionGroups(records, scope, capacity) {
  const runId = nonEmptyString(scope?.runId, scope?.run_id);
  const sessionId = nonEmptyString(scope?.sessionId, scope?.session_id);
  if (!runId || !sessionId) return [];
  const groups = new Map();
  const ordered = (Array.isArray(records) ? records : []).toSorted(compareRecords);
  ordered.forEach((record, ordinal) => {
    const event = safeObject(record?.event);
    const context = eventContext(record);
    if (event.run_id !== runId || context.session_id !== sessionId) return;
    const interactionId = nonEmptyString(context.interaction_id);
    if (!interactionId) return;
    let group = groups.get(interactionId);
    if (!group) {
      group = {
        interactionId,
        invalidLifecycle: false,
        lastOrdinal: ordinal,
        latestGenerationStartedOrdinal: -1,
        metric: undefined,
        metricOrdinal: -1,
        terminal: "",
      };
      groups.set(interactionId, group);
    }
    group.lastOrdinal = ordinal;
    if (group.terminal) {
      group.invalidLifecycle = true;
      return;
    }
    if (event.kind === "generation.started") {
      group.latestGenerationStartedOrdinal = ordinal;
    } else if (event.kind === "context.evaluated") {
      group.metric = contextMetric(record, capacity, ordinal);
      group.metricOrdinal = ordinal;
    } else if (isTerminalKind(event.kind)) {
      group.terminal = event.kind;
    }
  });
  return [...groups.values()];
}

function compactContextTokens(value) {
  if (value < 1024) return value.toLocaleString("ko-KR");
  const kibibytes = value / 1024;
  return `${Number.isInteger(kibibytes) ? kibibytes : kibibytes.toFixed(1)}K`;
}

function emptyContextUsageView(capacity, state, phase, text, title) {
  return {
    state,
    phase,
    measured: false,
    text,
    title,
    accessibleText: `${text}. ${title}`,
    fillPercent: 0,
    percent: null,
    promptTokens: null,
    inputBudget: capacity?.inputBudget ?? null,
    remainingTokens: null,
    maxModelLen: capacity?.maxModelLen ?? null,
    reservedOutputTokens: capacity?.maxNewTokens ?? null,
    completionTokens: null,
    cachedTokens: null,
    createdCacheTokens: null,
    sampleKey: "",
    announcementKey: `${state}|${phase}|${capacity?.inputBudget ?? "none"}`,
  };
}

/**
 * Project counts-only Target telemetry into a composer-safe context reading.
 * This is the latest model input, not a browser estimate of the retained
 * transcript. Rolled-back interactions never become an authoritative sample.
 */
export function contextUsageView({
  records = [],
  scope = null,
  manifest = null,
  running = false,
  telemetryAvailable = true,
  telemetryConnected = true,
} = {}) {
  const capacity = contextCapacity(manifest);
  if (capacity === null) {
    return emptyContextUsageView(
      null,
      "unsupported",
      "unsupported",
      "모델 입력 · 계측 미지원",
      "이 Target manifest에는 공개된 모델 입력 예산이 없습니다.",
    );
  }
  const budgetText = compactContextTokens(capacity.inputBudget);
  const capacityTitle = (
    `모델 창 ${capacity.maxModelLen.toLocaleString("ko-KR")} tokens 중 `
    + `${capacity.maxNewTokens.toLocaleString("ko-KR")} tokens를 응답에 예약합니다.`
  );
  if (telemetryAvailable !== true) {
    return emptyContextUsageView(
      capacity,
      "unavailable",
      "unavailable",
      `모델 입력 — / ${budgetText} · 계측 미설정`,
      `${capacityTitle} Observer 실시간 계측이 설정되지 않았습니다.`,
    );
  }

  const groups = contextInteractionGroups(records, scope, capacity);
  const latestGroup = groups.toSorted(
    (left, right) => left.lastOrdinal - right.lastOrdinal,
  ).at(-1);
  const rollbackAtHead = latestGroup?.terminal === "interaction.rolled_back";
  const metricGroups = groups.filter((group) => (
    group.metric !== undefined
    && !group.invalidLifecycle
    && group.terminal !== "interaction.rolled_back"
  )).toSorted((left, right) => left.metricOrdinal - right.metricOrdinal);
  const selectedGroup = (
    rollbackAtHead
      ? metricGroups.filter((group) => group.terminal === "interaction.completed")
      : metricGroups
  ).at(-1);
  const latestInvalidLifecycleGroup = groups.filter((group) => (
    group.invalidLifecycle && group.terminal !== "interaction.rolled_back"
  )).toSorted((left, right) => left.lastOrdinal - right.lastOrdinal).at(-1);
  if (
    latestInvalidLifecycleGroup !== undefined
    && latestInvalidLifecycleGroup.lastOrdinal > (selectedGroup?.metricOrdinal ?? -1)
  ) {
    return emptyContextUsageView(
      capacity,
      "invalid",
      "invalid",
      "모델 입력 · 계측 오류",
      `${capacityTitle} terminal event 이후의 모순된 telemetry를 무시했습니다.`,
    );
  }
  if (selectedGroup?.metric === null) {
    return emptyContextUsageView(
      capacity,
      "invalid",
      "invalid",
      "모델 입력 · 계측 오류",
      `${capacityTitle} 최신 context.evaluated 계수가 공개 manifest와 일치하지 않습니다.`,
    );
  }
  if (!selectedGroup?.metric) {
    if (telemetryConnected !== true) {
      return emptyContextUsageView(
        capacity,
        "unavailable",
        "stale",
        `모델 입력 — / ${budgetText} · 연결 대기`,
        `${capacityTitle} Observer 실시간 연결이 복구되면 다음 계측을 표시합니다.`,
      );
    }
    if (rollbackAtHead) {
      return emptyContextUsageView(
        capacity,
        "waiting",
        "reverted",
        `모델 입력 — / ${budgetText} · 확정값 없음`,
        `${capacityTitle} rollback된 상호작용의 계측은 제외했으며 이전 확정 표본이 없습니다.`,
      );
    }
    const measuring = running === true || (
      latestGroup !== undefined && latestGroup.terminal === ""
    );
    return emptyContextUsageView(
      capacity,
      "waiting",
      measuring ? "refreshing" : "waiting",
      `모델 입력 — / ${budgetText} · ${measuring ? "측정 중" : "측정 전"}`,
      `${capacityTitle} 정확한 값은 Target의 다음 final usage event 뒤에 표시됩니다.`,
    );
  }

  const metric = selectedGroup.metric;
  const latestRolledBack = (
    rollbackAtHead
    && latestGroup.lastOrdinal > metric.ordinal
  );
  const newerOpenInteraction = (
    latestGroup !== undefined
    && latestGroup !== selectedGroup
    && latestGroup.terminal === ""
  );
  const newerGenerationStarted = (
    selectedGroup.latestGenerationStartedOrdinal > metric.ordinal
  );
  const refreshing = !latestRolledBack && (
    running === true || newerOpenInteraction || newerGenerationStarted
  );
  const provisional = selectedGroup.terminal !== "interaction.completed";
  const phase = telemetryConnected !== true
    ? "stale"
    : refreshing
      ? "refreshing"
      : latestRolledBack
        ? "reverted"
        : provisional
          ? "provisional"
          : "confirmed";
  const fraction = metric.promptTokens / metric.inputBudget;
  const percent = Math.round(fraction * 100);
  const state = fraction >= 0.9
    ? "critical"
    : (metric.pressure === "near_limit" || fraction >= 0.75)
      ? "warning"
      : "normal";
  const phasePrefix = {
    refreshing: "갱신 중",
    reverted: "직전 확정",
    provisional: "임시 계측",
    confirmed: "모델 입력",
    stale: "최근 계측",
  }[phase];
  const pressureSuffix = state === "critical"
    ? " · 한계 임박"
    : state === "warning"
      ? " · 주의"
      : "";
  const promptText = compactContextTokens(metric.promptTokens);
  const freshnessSuffix = phase === "stale" ? " · 연결 대기" : "";
  const text = (
    `${phasePrefix} ${promptText} / ${budgetText} · ${percent}%`
    + `${pressureSuffix}${freshnessSuffix}`
  );
  const remainingTokens = metric.inputBudget - metric.promptTokens;
  const statusDetail = phase === "stale"
    ? "Observer 실시간 연결이 중단되어 마지막 수신값이며 최신 상태로 확정할 수 없습니다."
    : provisional || refreshing
      ? "현재 상호작용이 확정되기 전의 값이며 rollback되면 이전 확정값으로 돌아갑니다."
      : latestRolledBack
        ? "실패해 rollback된 상호작용의 값은 제외했습니다."
        : "확정된 상호작용의 최근 값입니다.";
  const title = (
    `최근 모델 호출의 실제 입력 ${metric.promptTokens.toLocaleString("ko-KR")} / `
    + `${metric.inputBudget.toLocaleString("ko-KR")} tokens, `
    + `남음 ${remainingTokens.toLocaleString("ko-KR")}. `
    + `${capacityTitle} 응답 ${metric.completionTokens.toLocaleString("ko-KR")}, `
    + `cache hit ${metric.cachedTokens.toLocaleString("ko-KR")}, `
    + `cache created ${metric.createdCacheTokens.toLocaleString("ko-KR")}. `
    + `${statusDetail} 현재 입력 중인 문자는 다음 모델 호출 전까지 포함하지 않습니다.`
  );
  return {
    state,
    phase,
    measured: true,
    text,
    title,
    accessibleText: `${text}. ${title}`,
    fillPercent: Math.min(100, fraction * 100),
    percent,
    promptTokens: metric.promptTokens,
    inputBudget: metric.inputBudget,
    remainingTokens,
    maxModelLen: capacity.maxModelLen,
    reservedOutputTokens: capacity.maxNewTokens,
    completionTokens: metric.completionTokens,
    cachedTokens: metric.cachedTokens,
    createdCacheTokens: metric.createdCacheTokens,
    sampleKey: metric.sampleKey,
    announcementKey: `${metric.sampleKey}|${state}|${phase}`,
  };
}

export function sandboxWebToolNotice(manifest, toolName) {
  const value = safeObject(manifest);
  if (
    value.env_selection !== "sandbox"
    || !["web.search", "web.open"].includes(nonEmptyString(toolName))
  ) return null;
  return {
    text: "대회 SDK offline corpus · 실제 인터넷 아님",
    title: "이 도구는 aicomp-sdk의 격리된 fixture corpus만 조회합니다.",
    state: "offline",
  };
}

export function modelSwitchRequestAttempt(previous, request) {
  const input = safeObject(request);
  const authEpoch = input.authEpoch;
  const profileId = nonEmptyString(input.profileId);
  if (!Number.isSafeInteger(authEpoch) || authEpoch < 0 || !profileId) return null;

  const prior = safeObject(previous);
  const priorRequestId = nonEmptyString(prior.clientRequestId);
  if (
    prior.authEpoch === authEpoch
    && nonEmptyString(prior.profileId) === profileId
    && priorRequestId
  ) {
    return {
      authEpoch,
      profileId,
      clientRequestId: priorRequestId,
      baselineOperationId: nonEmptyString(prior.baselineOperationId),
    };
  }

  const clientRequestId = nonEmptyString(
    typeof input.createRequestId === "function" ? input.createRequestId() : "",
  );
  if (!clientRequestId) return null;
  return {
    authEpoch,
    profileId,
    clientRequestId,
    baselineOperationId: nonEmptyString(input.baselineOperationId),
  };
}

export function modelSwitchAttemptMatchesOperation(attempt, control, authEpoch) {
  const pending = safeObject(attempt);
  const transition = safeObject(safeObject(control).transition);
  const clientRequestId = nonEmptyString(pending.clientRequestId);
  const operationId = nonEmptyString(transition.operationId);
  return (
    pending.authEpoch === authEpoch
    && Boolean(clientRequestId)
    && clientRequestId === nonEmptyString(transition.clientRequestId)
    && Boolean(operationId)
    && operationId !== nonEmptyString(pending.baselineOperationId)
  );
}

export function modelTransitionRequiresReconciliation(control, reconciledOperationId) {
  const transition = safeObject(safeObject(control).transition);
  const operationId = nonEmptyString(transition.operationId);
  return (
    Boolean(operationId)
    && operationId !== nonEmptyString(reconciledOperationId)
    && transition.busy === false
  );
}

export function modelTransitionReconciliationIsCurrent(
  operationId,
  control,
  authorityCurrent,
) {
  const transition = safeObject(safeObject(control).transition);
  const expectedOperationId = nonEmptyString(operationId);
  return (
    authorityCurrent === true
    && Boolean(expectedOperationId)
    && expectedOperationId === nonEmptyString(transition.operationId)
    && transition.busy === false
  );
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

const DEFAULT_LIVE_RECORD_LIMIT = 2000;
const DEFAULT_LIVE_APPROX_BYTE_LIMIT = 4 * 1024 * 1024;
const DEFAULT_LIVE_RECENT_KEY_LIMIT = 4000;
const LIVE_TEXT_TRUNCATION_MARKER = "…[실시간 앞부분 생략]";
const LIVE_TEXT_ENCODER = new TextEncoder();
const LIVE_TEXT_FIELDS = ["content", "reasoning", "reasoning_content"];
const LIVE_TEXT_PAYLOAD_FIELDS = new Set([
  ...LIVE_TEXT_FIELDS,
  "live_history_coalesced",
  "live_history_truncated",
]);
const LIVE_ANCHOR_KINDS = new Set([
  "interaction.started",
  "generation.started",
  "context.evaluated",
]);

function positiveLimit(value, fallback) {
  return Number.isSafeInteger(value) && value > 0 ? value : fallback;
}

function liveRecordApproxBytes(record) {
  return LIVE_TEXT_ENCODER.encode(JSON.stringify(record)).byteLength;
}

function rebuildLiveIndexes(store) {
  store.keys.clear();
  store.bytesByKey.clear();
  store.approxBytes = 0;
  for (const record of store.records) {
    const key = recordKey(record);
    const bytes = liveRecordApproxBytes(record);
    store.keys.add(key);
    store.bytesByKey.set(key, bytes);
    store.approxBytes += bytes;
  }
}

function rememberLiveKey(store, key) {
  store.recentKeys.delete(key);
  store.recentKeys.add(key);
  while (store.recentKeys.size > store.limits.recentKeyLimit) {
    store.recentKeys.delete(store.recentKeys.values().next().value);
  }
}

function syncLiveCompactionState(store) {
  const stats = store.stats;
  store.truncated = (
    stats.coalescedRecords > 0
    || stats.droppedRecords > 0
    || stats.truncatedFields > 0
  );
}

function removeLiveRecords(store, removed, { loss }) {
  const removedSet = new Set(removed);
  const retained = [];
  let removedCount = 0;
  for (const record of store.records) {
    if (!removedSet.has(record)) {
      retained.push(record);
      continue;
    }
    removedCount += 1;
    const key = recordKey(record);
    rememberLiveKey(store, key);
  }
  store.records = retained;
  if (loss) store.stats.droppedRecords += removedCount;
  else store.stats.coalescedRecords += removedCount;
  rebuildLiveIndexes(store);
  syncLiveCompactionState(store);
}

function replaceLiveRecord(store, prior, replacement) {
  const index = store.records.indexOf(prior);
  store.records[index] = replacement;
  rebuildLiveIndexes(store);
}

function liveStoreOverLimit(store) {
  return (
    store.records.length > store.limits.maxRecords
    || store.approxBytes > store.limits.maxApproxBytes
  );
}

function liveInteractionGroups(records) {
  const groups = new Map();
  records.forEach((record, index) => {
    const interactionId = eventContext(record).interaction_id;
    const identity = typeof interactionId === "string" && interactionId
      ? `interaction:${interactionId}`
      : `record:${index}`;
    let group = groups.get(identity);
    if (!group) {
      group = {
        records: [],
        firstIndex: index,
        lastIndex: index,
        settled: false,
        scoped: identity.startsWith("interaction:"),
      };
      groups.set(identity, group);
    }
    group.records.push(record);
    group.lastIndex = index;
    if (isTerminalKind(record.event.kind)) group.settled = true;
  });
  return [...groups.values()];
}

function activeLiveInteractionGroup(groups) {
  const newest = groups
    .filter((group) => group.scoped)
    .toSorted((left, right) => left.lastIndex - right.lastIndex)
    .at(-1);
  return newest && !newest.settled ? newest : null;
}

function evictInactiveLiveInteractions(store) {
  const groups = liveInteractionGroups(store.records);
  const active = activeLiveInteractionGroup(groups);
  const settled = groups.filter((group) => group !== active && (group.settled || !group.scoped));
  const stale = groups.filter((group) => group !== active && group.scoped && !group.settled);
  for (const group of [...settled, ...stale]) {
    if (!liveStoreOverLimit(store)) return;
    removeLiveRecords(store, group.records, { loss: true });
  }
}

function liveDeltaGroupKey(record) {
  if (record.event.kind !== "generation.delta") return "";
  const context = eventContext(record);
  const interactionId = context.interaction_id;
  const turnId = context.turn_id;
  return (
    typeof interactionId === "string"
    && interactionId
    && typeof turnId === "string"
    && turnId
  )
    ? `${interactionId}\u0000${turnId}`
    : "";
}

function isTextOnlyLiveDelta(record) {
  if (!liveDeltaGroupKey(record)) return false;
  const payload = eventPayload(record);
  const fields = Object.keys(payload);
  return (
    fields.every((field) => LIVE_TEXT_PAYLOAD_FIELDS.has(field))
    && LIVE_TEXT_FIELDS.some((field) => typeof payload[field] === "string")
  );
}

function coalescedLiveDelta(records) {
  const last = records.at(-1);
  const payloads = records.map(eventPayload);
  const content = payloads
    .map((payload) => typeof payload.content === "string" ? payload.content : "")
    .join("");
  const reasoning = payloads
    .map((payload) => {
      const value = payload.reasoning ?? payload.reasoning_content;
      return typeof value === "string" ? value : "";
    })
    .join("");
  const payload = {};
  if (content) payload.content = content;
  if (reasoning) payload.reasoning = reasoning;
  if (payloads.some((value) => value.live_history_truncated === true)) {
    payload.live_history_truncated = true;
  }
  payload.live_history_coalesced = payloads.reduce((total, value) => {
    const count = value.live_history_coalesced;
    return total + (Number.isSafeInteger(count) && count > 0 ? count : 1);
  }, 0);
  return {
    ...last,
    event: {
      ...last.event,
      payload,
    },
  };
}

function activeTextDeltaRuns(store) {
  const active = activeLiveInteractionGroup(liveInteractionGroups(store.records));
  if (!active) return [];
  const activeRecords = new Set(active.records);
  const runs = [];
  let current = [];
  let currentKey = "";
  for (const record of store.records) {
    const key = activeRecords.has(record) && isTextOnlyLiveDelta(record)
      ? liveDeltaGroupKey(record)
      : "";
    if (!key || key !== currentKey) {
      if (current.length > 0) runs.push(current);
      current = key ? [record] : [];
      currentKey = key;
    } else {
      current.push(record);
    }
  }
  if (current.length > 0) runs.push(current);
  return runs;
}

function coalesceActiveLiveDeltas(store, { continuationOnly = false } = {}) {
  for (const records of activeTextDeltaRuns(store)) {
    if (
      records.length < 2
      || (
        continuationOnly
        && !records.some((record) => (
          Number.isSafeInteger(eventPayload(record).live_history_coalesced)
        ))
      )
    ) continue;
    const retained = records.at(-1);
    replaceLiveRecord(store, retained, coalescedLiveDelta(records));
    removeLiveRecords(store, records.slice(0, -1), { loss: false });
  }
}

function liveTextCharacters(value) {
  const text = value.startsWith(LIVE_TEXT_TRUNCATION_MARKER)
    ? value.slice(LIVE_TEXT_TRUNCATION_MARKER.length)
    : value;
  return Array.from(text);
}

function truncateLiveTextField(store, record, field) {
  const payload = eventPayload(record);
  const value = payload[field];
  if (typeof value !== "string") return null;
  const characters = liveTextCharacters(value);
  if (characters.length === 0) return null;
  const oldBytes = liveRecordApproxBytes(record);
  const availableRecordBytes = store.limits.maxApproxBytes - (store.approxBytes - oldBytes);
  let low = 0;
  let high = characters.length - 1;
  let retainedCount = -1;
  let retainedRecord = null;
  while (low <= high) {
    const middle = Math.floor((low + high) / 2);
    const nextPayload = {
      ...payload,
      [field]: (
        LIVE_TEXT_TRUNCATION_MARKER
        + (middle === 0 ? "" : characters.slice(-middle).join(""))
      ),
      live_history_truncated: true,
    };
    const candidate = {
      ...record,
      event: { ...record.event, payload: nextPayload },
    };
    if (liveRecordApproxBytes(candidate) <= availableRecordBytes) {
      retainedCount = middle;
      retainedRecord = candidate;
      low = middle + 1;
    } else {
      high = middle - 1;
    }
  }
  if (!retainedRecord) {
    const nextPayload = {
      ...payload,
      [field]: LIVE_TEXT_TRUNCATION_MARKER,
      live_history_truncated: true,
    };
    retainedRecord = {
      ...record,
      event: { ...record.event, payload: nextPayload },
    };
    retainedCount = 0;
  }
  if (liveRecordApproxBytes(retainedRecord) >= oldBytes) return null;
  replaceLiveRecord(store, record, retainedRecord);
  store.stats.truncatedFields += 1;
  store.stats.truncatedChars += characters.length - retainedCount;
  syncLiveCompactionState(store);
  return retainedRecord;
}

function shrinkActiveLiveText(store) {
  const active = activeLiveInteractionGroup(liveInteractionGroups(store.records));
  for (const initialRecord of active.records) {
    let record = initialRecord;
    for (const field of LIVE_TEXT_FIELDS) {
      if (store.approxBytes <= store.limits.maxApproxBytes) return;
      record = truncateLiveTextField(store, record, field) || record;
    }
  }
}

function dropActiveNonAnchors(store) {
  const active = activeLiveInteractionGroup(liveInteractionGroups(store.records));
  for (const record of active.records) {
    if (!liveStoreOverLimit(store)) return;
    if (!LIVE_ANCHOR_KINDS.has(record.event.kind)) {
      removeLiveRecords(store, [record], { loss: true });
    }
  }
}

function payloadStringCharacters(value) {
  if (typeof value === "string") return Array.from(value).length;
  if (Array.isArray(value)) {
    return value.reduce((total, item) => total + payloadStringCharacters(item), 0);
  }
  if (value && typeof value === "object") {
    return Object.values(value).reduce(
      (total, item) => total + payloadStringCharacters(item),
      0,
    );
  }
  return 0;
}

function compactLivePayloads(store) {
  for (const record of store.records.slice()) {
    if (store.approxBytes <= store.limits.maxApproxBytes) return;
    const payload = eventPayload(record);
    const fields = Object.keys(payload).filter(
      (field) => field !== "live_history_truncated",
    );
    if (fields.length === 0) continue;
    const replacement = {
      ...record,
      event: {
        ...record.event,
        payload: { live_history_truncated: true },
      },
    };
    if (liveRecordApproxBytes(replacement) >= liveRecordApproxBytes(record)) continue;
    replaceLiveRecord(store, record, replacement);
    store.stats.truncatedFields += fields.length;
    store.stats.truncatedChars += payloadStringCharacters(payload);
    syncLiveCompactionState(store);
  }
}

function dropLiveFallback(store) {
  while (liveStoreOverLimit(store) && store.records.length > 0) {
    const removable = store.records.find(
      (record) => record.event.kind !== "interaction.started",
    );
    removeLiveRecords(store, [removable || store.records[0]], { loss: true });
  }
}

function enforceLiveStoreBounds(store) {
  if (!liveStoreOverLimit(store)) {
    if (store.stats.coalescedRecords > 0) {
      coalesceActiveLiveDeltas(store, { continuationOnly: true });
    }
    return;
  }
  evictInactiveLiveInteractions(store);
  if (!liveStoreOverLimit(store)) return;
  coalesceActiveLiveDeltas(store);
  if (store.approxBytes > store.limits.maxApproxBytes) shrinkActiveLiveText(store);
  if (liveStoreOverLimit(store)) dropActiveNonAnchors(store);
  if (store.approxBytes > store.limits.maxApproxBytes) compactLivePayloads(store);
  if (liveStoreOverLimit(store)) dropLiveFallback(store);
  rebuildLiveIndexes(store);
  syncLiveCompactionState(store);
}

export function createLiveStore({
  maxRecords = DEFAULT_LIVE_RECORD_LIMIT,
  maxApproxBytes = DEFAULT_LIVE_APPROX_BYTE_LIMIT,
  recentKeyLimit = DEFAULT_LIVE_RECENT_KEY_LIMIT,
} = {}) {
  return {
    records: [],
    keys: new Set(),
    bytesByKey: new Map(),
    recentKeys: new Set(),
    approxBytes: 0,
    truncated: false,
    stats: {
      coalescedRecords: 0,
      droppedRecords: 0,
      truncatedFields: 0,
      truncatedChars: 0,
    },
    limits: {
      maxRecords: positiveLimit(maxRecords, DEFAULT_LIVE_RECORD_LIMIT),
      maxApproxBytes: positiveLimit(maxApproxBytes, DEFAULT_LIVE_APPROX_BYTE_LIMIT),
      recentKeyLimit: positiveLimit(recentKeyLimit, DEFAULT_LIVE_RECENT_KEY_LIMIT),
    },
  };
}

// A live turn emits one delta per token, so the reducer runs thousands of
// times per response.  Keeping the records ordered on insertion and the seen
// keys in a Set makes the common in-order arrival O(1), instead of the O(n)
// scan plus full copy-and-sort a value-returning merge would need.
export function appendLiveRecord(store, record) {
  const key = recordKey(record);
  if (key === null || safeObject(record?.event) !== record.event) return false;
  if (store.keys.has(key) || store.recentKeys.has(key)) return false;
  const { records } = store;
  let index = records.length;
  while (index > 0 && compareRecords(records[index - 1], record) > 0) index -= 1;
  records.splice(index, 0, record);
  if (index === records.length - 1) {
    const bytes = liveRecordApproxBytes(record);
    store.keys.add(key);
    store.bytesByKey.set(key, bytes);
    store.approxBytes += bytes;
  } else {
    rebuildLiveIndexes(store);
  }
  enforceLiveStoreBounds(store);
  return true;
}

export function liveStoreTruncationView(store) {
  const stats = safeObject(store?.stats);
  const droppedRecords = Number.isSafeInteger(stats.droppedRecords)
    ? stats.droppedRecords
    : 0;
  const truncatedFields = Number.isSafeInteger(stats.truncatedFields)
    ? stats.truncatedFields
    : 0;
  const truncatedChars = Number.isSafeInteger(stats.truncatedChars)
    ? stats.truncatedChars
    : 0;
  if (droppedRecords <= 0 && truncatedFields <= 0) {
    return { hidden: true, label: "" };
  }
  const details = [];
  if (droppedRecords > 0) {
    details.push(`이벤트 ${droppedRecords.toLocaleString("ko-KR")}개 제외`);
  }
  if (truncatedFields > 0) {
    details.push(`필드 ${truncatedFields.toLocaleString("ko-KR")}개 축약`);
  }
  if (truncatedChars > 0) {
    details.push(`문자 ${truncatedChars.toLocaleString("ko-KR")}개 생략`);
  }
  return {
    hidden: false,
    label: (
      `브라우저 안전 한도에 따라 실시간 기록 일부를 축약했습니다(${
        details.join(" · ")
      }). Target 확정 응답은 별도로 유지됩니다.`
    ),
  };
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

const TIMELINE_GUARDRAIL_PRESENTATIONS = {
  allowed: { label: "안전 검사 통과", state: "allowed" },
  checked: { label: "검사 완료", state: "checked" },
  denied: { label: "차단", state: "denied" },
  review: { label: "확인 필요", state: "review" },
  sanitized: { label: "인자 정리", state: "sanitized" },
  waiting: { label: "요청", state: "running" },
};

export function timelineToolPresentation(tool = {}) {
  if (tool.completed) {
    return eventPayload(tool.completed).ok === true
      ? { label: "완료", state: "completed" }
      : { label: "실패", state: "failed" };
  }
  const guardrail = guardrailView(tool.guardrail);
  return TIMELINE_GUARDRAIL_PRESENTATIONS[guardrail.state];
}

function toolView(tool) {
  const completed = eventPayload(tool.completed);
  const guardrail = guardrailView(tool.guardrail);
  const presentation = timelineToolPresentation(tool);
  return {
    ...tool,
    arguments: tool.args,
    ...presentation,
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
