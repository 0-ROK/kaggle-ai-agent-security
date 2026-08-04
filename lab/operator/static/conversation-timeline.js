import {
  buildInteractionCore,
  compareRecords,
  eventContext,
  eventPayload,
  recordKey,
} from "../../web/static/telemetry-model.js";
import { mergeArchiveRecords } from "../../web/static/archive-model.js";

const SETTLED_EXCHANGE_STATUSES = new Set(["completed", "failed", "ambiguous"]);
const DEFINITIVE_CONTINUATION_ERROR_CODES = new Set([
  "invalid_continuation_request",
  "continuation_source_not_found",
  "continuation_source_ineligible",
  "continuation_request_conflict",
  "continuation_request_expired",
  "continuation_request_quota_exceeded",
  "continuation_retry_expired",
  "continuation_scope_reused",
  "continuation_state_invalid",
  "conversation_creation_cancelled",
  "invalid_continuation_state",
  "target_session_create_failed",
]);
const DEFAULT_PREFIX_RECORD_LIMIT = 4000;
const DEFAULT_PREFIX_SCAN_PAGE_LIMIT = 80;
const DEFAULT_PREFIX_SCAN_EVENT_LIMIT = 20_000;
const CONTINUATION_ELIGIBILITY = Object.freeze({
  checking: Object.freeze({
    state: "source_checking",
    reason: "보존 기록의 안전한 재개 가능성을 확인하고 있습니다.",
  }),
  ineligible: Object.freeze({
    state: "source_ineligible",
    reason: "서버가 이 보존 snapshot을 안전한 재개 원본으로 검증하지 못했습니다.",
  }),
  not_found: Object.freeze({
    state: "source_not_found",
    reason: "선택한 보존 기록이 더 이상 존재하지 않습니다.",
  }),
  unavailable: Object.freeze({
    state: "source_check_unavailable",
    reason: "보존 기록의 재개 가능성을 확인할 수 없습니다.",
  }),
});

function continuationEligibilityResult(state, reasonCode = null) {
  const view = CONTINUATION_ELIGIBILITY[state] || CONTINUATION_ELIGIBILITY.unavailable;
  return {
    state,
    reasonCode,
    reason: state === "eligible" ? "" : view.reason,
    eligible: false,
    source: null,
    snapshotCursor: null,
    snapshotCurrent: false,
    lifecycle: null,
  };
}

function exactEligibilityFields(value, fields) {
  return (
    value !== null
    && typeof value === "object"
    && !Array.isArray(value)
    && Object.keys(value).length === fields.length
    && fields.every((field) => Object.hasOwn(value, field))
  );
}

function exactEligibilityIdentifier(value) {
  return typeof value === "string" && value.length > 0 && value === value.trim();
}

export function continuationEligibilityAfterResponse(value, expected = {}) {
  const unavailable = () => continuationEligibilityResult("unavailable");
  const expectation = (
    expected !== null
    && typeof expected === "object"
    && !Array.isArray(expected)
  ) ? expected : {};
  if (!exactEligibilityFields(value, [
    "source",
    "snapshot_cursor",
    "snapshot_current",
    "lifecycle",
    "eligible",
    "reason_code",
  ])) return unavailable();
  const source = value.source;
  if (
    !exactEligibilityFields(source, ["run_id", "session_id"])
    || !exactEligibilityIdentifier(source.run_id)
    || !exactEligibilityIdentifier(source.session_id)
  ) return unavailable();
  const snapshotCursor = value.snapshot_cursor;
  if (
    !Number.isSafeInteger(snapshotCursor)
    || snapshotCursor < 0
    || typeof value.snapshot_current !== "boolean"
    || typeof value.eligible !== "boolean"
  ) return unavailable();
  const lifecycle = value.lifecycle;
  if (!exactEligibilityFields(lifecycle, ["state", "kind", "cursor"])) {
    return unavailable();
  }
  if (!["active", "poisoned", "terminal", "invalid"].includes(lifecycle.state)) {
    return unavailable();
  }
  if (lifecycle.state === "terminal") {
    if (
      !["session.deleted", "session.expired"].includes(lifecycle.kind)
      || !Number.isSafeInteger(lifecycle.cursor)
      || lifecycle.cursor < 1
      || lifecycle.cursor > snapshotCursor
    ) return unavailable();
  } else if (lifecycle.state === "poisoned") {
    if (
      lifecycle.kind !== null
      || !Number.isSafeInteger(lifecycle.cursor)
      || lifecycle.cursor < 1
      || lifecycle.cursor > snapshotCursor
    ) return unavailable();
  } else if (lifecycle.kind !== null || lifecycle.cursor !== null) {
    return unavailable();
  }

  let expectedReason = null;
  if (lifecycle.state === "active") {
    expectedReason = value.snapshot_current ? "session_not_terminal" : "snapshot_stale";
  } else if (lifecycle.state === "poisoned") {
    expectedReason = "session_poisoned";
  } else if (lifecycle.state === "invalid") {
    expectedReason = "session_lifecycle_invalid";
  } else if (!value.snapshot_current) {
    expectedReason = "snapshot_stale";
  } else if (!value.eligible) {
    expectedReason = "continuation_source_ineligible";
  }
  if (
    value.reason_code !== expectedReason
    || value.eligible !== (
      lifecycle.state === "terminal"
      && value.snapshot_current
      && value.reason_code === null
    )
  ) return unavailable();
  if (
    (Object.hasOwn(expectation, "runId") && expectation.runId !== source.run_id)
    || (
      Object.hasOwn(expectation, "sessionId")
      && expectation.sessionId !== source.session_id
    )
    || (
      Object.hasOwn(expectation, "snapshotCursor")
      && expectation.snapshotCursor !== snapshotCursor
    )
  ) return unavailable();

  const state = value.eligible ? "eligible" : "ineligible";
  return {
    ...continuationEligibilityResult(state, value.reason_code),
    eligible: value.eligible,
    source: { runId: source.run_id, sessionId: source.session_id },
    snapshotCursor,
    snapshotCurrent: value.snapshot_current,
    lifecycle: {
      state: lifecycle.state,
      kind: lifecycle.kind,
      cursor: lifecycle.cursor,
    },
  };
}

export function continuationEligibilityAfterTransport(error) {
  if (
    error?.status === 409
    && error.code === "continuation_source_ineligible"
  ) {
    return continuationEligibilityResult("ineligible", error.code);
  }
  if (
    error?.status === 404
    && error.code === "continuation_source_not_found"
  ) {
    return continuationEligibilityResult("not_found", error.code);
  }
  return continuationEligibilityResult("unavailable");
}

export function conversationReadFenceMatches(expected, current) {
  return (
    Number.isSafeInteger(expected?.authEpoch)
    && expected.authEpoch >= 0
    && Number.isSafeInteger(expected?.mutationEpoch)
    && expected.mutationEpoch >= 0
    && expected.authEpoch === current?.authEpoch
    && expected.mutationEpoch === current?.mutationEpoch
  );
}

export function conversationHasServerMessage(
  conversation,
  { conversationId, clientMessageId } = {},
) {
  if (
    typeof conversationId !== "string"
    || !conversationId
    || conversation?.id !== conversationId
    || typeof clientMessageId !== "string"
    || !clientMessageId
    || !Array.isArray(conversation?.messages)
  ) return false;
  return conversation.messages.some((message) => (
    message?.id === clientMessageId
    && typeof message.public_correlation === "string"
    && Boolean(message.public_correlation)
  ));
}

export function archiveEventPaginationView({
  archiveMode = false,
  hasSession = false,
  nextCursor = null,
  recordCount = 0,
  capped = false,
  loading = false,
} = {}) {
  const count = Number.isSafeInteger(recordCount) && recordCount >= 0 ? recordCount : 0;
  return {
    hidden: !archiveMode || !hasSession || nextCursor === null,
    disabled: loading === true,
    label: loading === true ? "다음 이벤트 불러오는 중…" : "다음 이벤트 더 불러오기",
    note: capped === true
      ? (
        `최근 이벤트 ${count.toLocaleString("ko-KR")}건 표시`
        + " · 앞서 불러온 기록은 브라우저 안전 한도로 생략되었습니다."
      )
      : (
        `이벤트 ${count.toLocaleString("ko-KR")}건 재구성`
        + (nextCursor === null ? "" : " · 다음 기록이 있습니다.")
      ),
  };
}

export function conversationItemRevision(item) {
  return JSON.stringify(item ?? null);
}

function semanticToolState(tool, index) {
  const requestedId = tool?.requested?.event?.event_id;
  const decision = eventPayload(tool?.guardrail).decision;
  const action = (
    decision
    && typeof decision === "object"
    && !Array.isArray(decision)
    && typeof decision.action === "string"
  )
    ? decision.action
    : "";
  const completion = tool?.completed
    ? eventPayload(tool.completed).ok === true ? "completed" : "failed"
    : "pending";
  return [
    typeof requestedId === "string" && requestedId ? requestedId : `tool:${index}`,
    typeof tool?.name === "string" ? tool.name : "",
    action,
    completion,
  ];
}

function authoritativeToolState(tool, index) {
  const value = tool && typeof tool === "object" && !Array.isArray(tool) ? tool : {};
  return [
    typeof value.id === "string" ? value.id : `tool:${index}`,
    typeof value.name === "string" ? value.name : "",
    typeof value.status === "string" ? value.status : "",
    typeof value.state === "string" ? value.state : "",
    value.ok === true ? "ok" : value.ok === false ? "failed" : "",
  ];
}

function conversationSemanticRevision(item) {
  if (!item) return "";
  return JSON.stringify({
    status: typeof item.status === "string" ? item.status : "",
    streaming: item.streaming === true,
    provisional: item.provisional === true,
    source: typeof item.source === "string" ? item.source : "",
    failureDiagnostic: item.failureDiagnostic || null,
    tools: Array.isArray(item.toolStages)
      ? item.toolStages.map(semanticToolState)
      : [],
    authoritativeTools: Array.isArray(item.authoritativeToolEvents)
      ? item.authoritativeToolEvents.map(authoritativeToolState)
      : [],
  });
}

export function conversationAnnouncementKey({
  scopeKey = "",
  capabilityState = "",
  lastItem = null,
  connectionState = "",
} = {}) {
  return [
    scopeKey,
    capabilityState,
    typeof lastItem?.key === "string" ? lastItem.key : "",
    conversationSemanticRevision(lastItem),
    connectionState,
  ].join("|");
}

function continuationScopeKey(source) {
  const runId = typeof source?.run_id === "string" ? source.run_id : "";
  const sessionId = typeof source?.session_id === "string" ? source.session_id : "";
  if (
    !runId
    || !sessionId
    || runId !== runId.trim()
    || sessionId !== sessionId.trim()
  ) return "";
  return JSON.stringify([runId, sessionId]);
}

function continuationSnapshotToken(value) {
  return (
    typeof value === "string"
    && value
    && value.length <= 2048
    && /^v1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(value)
  ) ? value : "";
}

function continuationSourceKey(source) {
  const scopeKey = continuationScopeKey(source);
  const snapshot = continuationSnapshotToken(source?.snapshot);
  return scopeKey && snapshot
    ? JSON.stringify([source.run_id, source.session_id, snapshot])
    : "";
}

export function continuationFailureSelectionMatches(expected, current) {
  const expectedSourceKey = continuationSourceKey(expected?.source);
  return (
    Number.isSafeInteger(expected?.archiveEpoch)
    && expected.archiveEpoch >= 0
    && expected.archiveEpoch === current?.archiveEpoch
    && expectedSourceKey !== ""
    && expectedSourceKey === continuationSourceKey(current?.source)
  );
}

function continuationClientRequestId(value) {
  return (
    typeof value === "string"
    && value
    && value.length <= 128
    && /^[\x20-\x7E]+$/.test(value)
  ) ? value : "";
}

export function continuationRequestAttempt(previous, {
  authEpoch,
  source,
  createRequestId,
} = {}) {
  const scopeKey = continuationScopeKey(source);
  if (!scopeKey) return null;
  if (previous?.authEpoch === authEpoch) {
    return continuationScopeKey(previous.source) === scopeKey ? previous : null;
  }
  const sourceKey = continuationSourceKey(source);
  if (!sourceKey) return null;
  if (typeof createRequestId !== "function") return null;
  const clientRequestId = continuationClientRequestId(createRequestId());
  if (!clientRequestId) return null;
  return {
    authEpoch,
    sourceKey,
    source: {
      run_id: source.run_id,
      session_id: source.session_id,
      snapshot: source.snapshot,
    },
    clientRequestId,
    requestedSeed: null,
    recoveryStatus: "retry_required",
  };
}

export function continuationAttemptFromRecovery(recovery, { authEpoch } = {}) {
  if (
    !recovery
    || typeof recovery !== "object"
    || Array.isArray(recovery)
    || !["in_progress", "retry_required"].includes(recovery.status)
  ) return null;
  const sourceKey = continuationSourceKey(recovery.source);
  const clientRequestId = continuationClientRequestId(recovery.client_request_id);
  const requestedSeed = recovery.requested_seed ?? null;
  if (
    !sourceKey
    || !clientRequestId
    || (
      requestedSeed !== null
      && (
        !Number.isSafeInteger(requestedSeed)
        || requestedSeed < 0
        || requestedSeed >= 2 ** 31
      )
    )
  ) return null;
  return {
    authEpoch,
    sourceKey,
    source: {
      run_id: recovery.source.run_id,
      session_id: recovery.source.session_id,
      snapshot: recovery.source.snapshot,
    },
    clientRequestId,
    requestedSeed,
    recoveryStatus: recovery.status,
  };
}

export function continuationAttemptFromRecoveryResponse(previous, response, {
  authEpoch,
  locallyInFlight = false,
} = {}) {
  const value = (
    response
    && typeof response === "object"
    && !Array.isArray(response)
  ) ? response : {};
  if (Object.hasOwn(value, "continuation_recovery")) {
    return continuationAttemptFromRecovery(value.continuation_recovery, {
      authEpoch,
    }) || previous;
  }
  return locallyInFlight ? previous : null;
}

export function continuationRequestPayload(attempt) {
  const sourceKey = continuationSourceKey(attempt?.source);
  const clientRequestId = continuationClientRequestId(attempt?.clientRequestId);
  if (!sourceKey || sourceKey !== attempt?.sourceKey || !clientRequestId) return null;
  const payload = {
    client_request_id: clientRequestId,
    source: {
      run_id: attempt.source.run_id,
      session_id: attempt.source.session_id,
      snapshot: attempt.source.snapshot,
    },
  };
  if (Number.isSafeInteger(attempt.requestedSeed)) payload.seed = attempt.requestedSeed;
  return payload;
}

const EMPTY_CONTINUATION_PENDING_VIEW = {
  pending: false,
  sourceMatches: false,
  blocked: false,
  retry: false,
  reason: "",
};

export function continuationPendingView(attempt, { authEpoch, source } = {}) {
  const attemptSourceKey = continuationSourceKey(attempt?.source);
  if (
    attempt?.authEpoch !== authEpoch
    || !attemptSourceKey
    || attempt.sourceKey !== attemptSourceKey
    || !continuationClientRequestId(attempt.clientRequestId)
  ) return { ...EMPTY_CONTINUATION_PENDING_VIEW };
  const selectedScopeKey = continuationScopeKey(source);
  const sourceMatches = selectedScopeKey === continuationScopeKey(attempt.source);
  const retryRequired = attempt.recoveryStatus !== "in_progress";
  const sourceLabel = `run ${attempt.source.run_id} · session ${attempt.source.session_id}`;
  return {
    pending: true,
    sourceMatches,
    blocked: !sourceMatches || !retryRequired,
    retry: sourceMatches && retryRequired,
    reason: sourceMatches && !retryRequired
      ? (
        "서버에서 보존 기록 계속하기 요청을 처리 중입니다. "
        + `${sourceLabel}의 상태가 확정될 때까지 다른 작업은 잠깁니다.`
      )
      : sourceMatches
      ? (
        "이 계속하기 요청의 결과가 확정되지 않았습니다. "
        + `${sourceLabel}에서 같은 요청 ID로 다시 시도합니다.`
      )
      : (
        `결과가 확정되지 않은 계속하기 요청이 ${sourceLabel}에 남아 있습니다. `
        + "해당 기록으로 돌아가 같은 요청 ID로 다시 시도하세요."
      ),
  };
}

export function continuationRecoveryView(attempt, { authEpoch } = {}) {
  return continuationPendingView(attempt, {
    authEpoch,
    source: attempt?.source,
  });
}

export function archiveContinuationSnapshotAfter(previous, incoming, {
  append = false,
} = {}) {
  const snapshot = continuationSnapshotToken(incoming);
  if (!snapshot) {
    return {
      snapshot: "",
      state: "unavailable",
      error: "보존 이벤트 페이지에 인증된 snapshot이 없어 이 기록에서 계속할 수 없습니다.",
    };
  }
  if (append && (!previous || previous !== snapshot)) {
    return {
      snapshot: "",
      state: "unavailable",
      error: "보존 이벤트 페이지의 snapshot 연속성을 확인하지 못해 계속하기를 잠갔습니다.",
    };
  }
  return { snapshot, state: "ready", error: "" };
}

export function continuationAttemptAfter(attempt, {
  succeeded = false,
  code = null,
} = {}) {
  const definitiveError = DEFINITIVE_CONTINUATION_ERROR_CODES.has(code);
  return succeeded || definitiveError ? null : attempt;
}

function prefixIdentifier(value) {
  return typeof value === "string" && value && value === value.trim() ? value : "";
}

export function continuationPrefixIdentity(conversation) {
  const continuation = conversation?.continuation;
  if (continuation?.kind !== "context_fork") return null;
  const childConversationId = prefixIdentifier(conversation?.id);
  const runId = prefixIdentifier(continuation.source?.run_id);
  const sessionId = prefixIdentifier(continuation.source?.session_id);
  const snapshotMaxEventId = continuation.cutoff?.snapshot_max_event_id;
  const firstEventId = continuation.cutoff?.first_event_id;
  const lastEventId = continuation.cutoff?.last_event_id;
  const firstSequence = continuation.cutoff?.first_sequence;
  const lastSequence = continuation.cutoff?.last_sequence;
  const transcriptDigest = prefixIdentifier(continuation.transcript_digest);
  if (
    !childConversationId
    || !runId
    || !sessionId
    || !Number.isSafeInteger(snapshotMaxEventId)
    || snapshotMaxEventId < 0
    || !Number.isSafeInteger(firstEventId)
    || firstEventId <= 0
    || !Number.isSafeInteger(lastEventId)
    || lastEventId < firstEventId
    || lastEventId > snapshotMaxEventId
    || !Number.isSafeInteger(firstSequence)
    || firstSequence <= 0
    || !Number.isSafeInteger(lastSequence)
    || lastSequence < firstSequence
    || !transcriptDigest
  ) return null;
  return {
    key: JSON.stringify([
      childConversationId,
      runId,
      sessionId,
      snapshotMaxEventId,
      firstEventId,
      lastEventId,
      firstSequence,
      lastSequence,
      transcriptDigest,
    ]),
    childConversationId,
    scope: { runId, sessionId },
    snapshotMaxEventId,
    firstEventId,
    lastEventId,
    firstSequence,
    lastSequence,
    transcriptDigest,
  };
}

export function continuationPrefixIdentityMatches(expected, conversation) {
  if (typeof expected?.key !== "string" || !expected.key) return false;
  return continuationPrefixIdentity(conversation)?.key === expected.key;
}

function prefixScanLimit(value, fallback) {
  return Number.isSafeInteger(value) && value > 0 ? value : fallback;
}

export function startContinuationPrefixScan(identity, {
  maxRecords = DEFAULT_PREFIX_RECORD_LIMIT,
  maxPages = DEFAULT_PREFIX_SCAN_PAGE_LIMIT,
  maxEvents = DEFAULT_PREFIX_SCAN_EVENT_LIMIT,
} = {}) {
  return {
    identity,
    tailRecords: [],
    pagesScanned: 0,
    eventsScanned: 0,
    nextCursor: null,
    status: "scanning",
    lastRowId: null,
    rowOrderTrusted: true,
    firstEventObserved: false,
    lastEventObserved: false,
    firstSequenceObserved: false,
    lastSequenceObserved: false,
    cutoffScopeCoherent: true,
    limits: {
      maxRecords: prefixScanLimit(maxRecords, DEFAULT_PREFIX_RECORD_LIMIT),
      maxPages: prefixScanLimit(maxPages, DEFAULT_PREFIX_SCAN_PAGE_LIMIT),
      maxEvents: prefixScanLimit(maxEvents, DEFAULT_PREFIX_SCAN_EVENT_LIMIT),
    },
  };
}

function prefixRecordWithinCutoff(record, identity) {
  const context = eventContext(record);
  return (
    Number.isSafeInteger(record?.id)
    && record.id >= identity.firstEventId
    && record.id <= identity.lastEventId
    && record.id <= identity.snapshotMaxEventId
    && Number.isSafeInteger(record?.event?.sequence)
    && record.event.sequence >= identity.firstSequence
    && record.event.sequence <= identity.lastSequence
    && record.event.run_id === identity.scope.runId
    && context.session_id === identity.scope.sessionId
  );
}

function positiveRowId(record) {
  return Number.isSafeInteger(record?.id) && record.id > 0 ? record.id : null;
}

function observePrefixPage(scan, records) {
  let rowOrderTrusted = scan.rowOrderTrusted === true;
  let lastRowId = Number.isSafeInteger(scan.lastRowId) && scan.lastRowId > 0
    ? scan.lastRowId
    : null;
  if (rowOrderTrusted) {
    for (const record of records) {
      const rowId = positiveRowId(record);
      if (rowId === null || (lastRowId !== null && rowId <= lastRowId)) {
        rowOrderTrusted = false;
        break;
      }
      lastRowId = rowId;
    }
  }
  const crossingIndex = rowOrderTrusted
    ? records.findIndex((record) => record.id > scan.identity.snapshotMaxEventId)
    : -1;
  const processedRecords = crossingIndex < 0 ? records : records.slice(0, crossingIndex);
  let firstEventObserved = scan.firstEventObserved === true;
  let lastEventObserved = scan.lastEventObserved === true;
  let firstSequenceObserved = scan.firstSequenceObserved === true;
  let lastSequenceObserved = scan.lastSequenceObserved === true;
  let cutoffScopeCoherent = scan.cutoffScopeCoherent === true;
  for (const record of records) {
    const rowId = positiveRowId(record);
    const sequence = record?.event?.sequence;
    const context = eventContext(record);
    const exactScope = (
      record?.event?.run_id === scan.identity.scope.runId
      && context.session_id === scan.identity.scope.sessionId
    );
    const withinCutoff = (
      exactScope
      && rowId !== null
      && rowId >= scan.identity.firstEventId
      && rowId <= scan.identity.lastEventId
      && rowId <= scan.identity.snapshotMaxEventId
    );
    firstEventObserved ||= withinCutoff && rowId === scan.identity.firstEventId;
    lastEventObserved ||= withinCutoff && rowId === scan.identity.lastEventId;
    firstSequenceObserved ||= withinCutoff && sequence === scan.identity.firstSequence;
    lastSequenceObserved ||= withinCutoff && sequence === scan.identity.lastSequence;
    if (
      !exactScope
      || (
        rowId === null
        || (
          rowId <= scan.identity.snapshotMaxEventId
          && (
            rowId < scan.identity.firstEventId
            || rowId > scan.identity.lastEventId
            || !Number.isSafeInteger(sequence)
            || sequence < scan.identity.firstSequence
            || sequence > scan.identity.lastSequence
          )
        )
      )
    ) cutoffScopeCoherent = false;
  }
  return {
    processedRecords,
    cutoffCrossed: crossingIndex >= 0,
    lastRowId,
    rowOrderTrusted,
    firstEventObserved,
    lastEventObserved,
    firstSequenceObserved,
    lastSequenceObserved,
    cutoffScopeCoherent,
  };
}

export function continuationPrefixScanRequestLimit(scan, pageLimit) {
  if (scan?.status !== "scanning") return 0;
  const requested = prefixScanLimit(pageLimit, 1);
  const remainingPages = scan.limits.maxPages - scan.pagesScanned;
  const remainingEvents = scan.limits.maxEvents - scan.eventsScanned;
  return remainingPages <= 0 || remainingEvents <= 0
    ? 0
    : Math.min(requested, remainingEvents);
}

export function advanceContinuationPrefixScan(scan, incoming, {
  nextCursor = null,
} = {}) {
  if (scan?.status !== "scanning") return scan;
  const records = Array.isArray(incoming) ? incoming : [];
  const remainingEvents = Math.max(0, scan.limits.maxEvents - scan.eventsScanned);
  const scannedPage = records.slice(0, remainingEvents);
  const pageFullyScanned = scannedPage.length === records.length;
  const observation = observePrefixPage(scan, scannedPage);
  const pagesScanned = scan.pagesScanned + 1;
  const eventsScanned = scan.eventsScanned + observation.processedRecords.length;
  const tailRecords = mergeArchiveRecords(
    scan.tailRecords,
    observation.processedRecords.filter(
      (record) => prefixRecordWithinCutoff(record, scan.identity),
    ),
    scan.limits.maxRecords,
  );
  const archiveBoundaryReached = (
    observation.cutoffCrossed
    || (nextCursor === null && pageFullyScanned)
  );
  const budgetExhausted = (
    !archiveBoundaryReached
    && (
      !pageFullyScanned
      || pagesScanned >= scan.limits.maxPages
      || eventsScanned >= scan.limits.maxEvents
    )
  );
  const cutoffVerified = (
    observation.rowOrderTrusted
    && observation.cutoffScopeCoherent
    && observation.firstEventObserved
    && observation.lastEventObserved
    && observation.firstSequenceObserved
    && observation.lastSequenceObserved
  );
  return {
    ...scan,
    tailRecords,
    pagesScanned,
    eventsScanned,
    nextCursor: archiveBoundaryReached || budgetExhausted ? null : nextCursor,
    status: archiveBoundaryReached
      ? cutoffVerified ? "complete" : "partial"
      : budgetExhausted ? "partial" : "scanning",
    lastRowId: observation.lastRowId,
    rowOrderTrusted: observation.rowOrderTrusted,
    firstEventObserved: observation.firstEventObserved,
    lastEventObserved: observation.lastEventObserved,
    firstSequenceObserved: observation.firstSequenceObserved,
    lastSequenceObserved: observation.lastSequenceObserved,
    cutoffScopeCoherent: observation.cutoffScopeCoherent,
  };
}

export function continuationPrefixScanResult(scan) {
  const complete = scan?.status === "complete";
  return {
    status: complete ? "complete" : scan?.status === "partial" ? "partial" : "scanning",
    records: complete ? scan.tailRecords : [],
    error: scan?.status === "partial"
      ? (
        "이전 대화의 cutoff 경계와 양 끝점을 검증하지 못했습니다. "
        + "불연속 표본은 표시하지 않습니다."
      )
      : "",
  };
}

export function reconcileKeyedConversationRows(
  container,
  rowsByKey,
  revisionsByKey,
  items,
  { keyOf, revisionOf, createRow, updateRow },
) {
  const retained = new Set();
  for (const [index, item] of items.entries()) {
    let key = String(keyOf(item, index));
    if (retained.has(key)) key = `${key}#${index}`;
    retained.add(key);
    let row = rowsByKey.get(key);
    if (!row) {
      row = createRow(key, item, index);
      rowsByKey.set(key, row);
    }
    const revision = String(revisionOf(item, index));
    if (revisionsByKey.get(key) !== revision) {
      updateRow(row, item, index);
      revisionsByKey.set(key, revision);
    }
    const current = container.children[index] || null;
    if (current !== row) container.insertBefore(row, current);
  }
  for (const [key, row] of rowsByKey) {
    if (retained.has(key)) continue;
    container.removeChild(row);
    rowsByKey.delete(key);
    revisionsByKey.delete(key);
  }
}

export function captureConversationAnchor(scrollContainer, listContainer) {
  const top = scrollContainer.getBoundingClientRect().top;
  const row = [...listContainer.children].find(
    (candidate) => candidate.getBoundingClientRect().bottom > top,
  );
  if (!row) return null;
  const key = row.dataset?.timelineKey;
  if (typeof key !== "string" || !key) return null;
  return {
    key,
    offset: row.getBoundingClientRect().top - top,
  };
}

export function restoreConversationAnchor(scrollContainer, rowsByKey, anchor) {
  if (
    !anchor
    || typeof anchor.key !== "string"
    || !Number.isFinite(anchor.offset)
  ) return false;
  const row = rowsByKey.get(anchor.key);
  if (!row) return false;
  const top = scrollContainer.getBoundingClientRect().top;
  scrollContainer.scrollTop += row.getBoundingClientRect().top - top - anchor.offset;
  return true;
}

function selectedScope(scope) {
  return {
    runId: typeof scope?.runId === "string" ? scope.runId : "",
    sessionId: typeof scope?.sessionId === "string" ? scope.sessionId : "",
  };
}

function scopeAllowsEmptySelection(scope) {
  const runId = scope?.runId;
  const sessionId = scope?.sessionId;
  const runMissing = runId === undefined || runId === null || runId === "";
  const sessionMissing = (
    sessionId === undefined
    || sessionId === null
    || sessionId === ""
  );
  const runValid = (
    typeof runId === "string"
    && Boolean(runId)
    && runId === runId.trim()
  );
  return sessionMissing && (runMissing || runValid);
}

function scopeIsValid(scope) {
  return Boolean(
    scope.runId
    && scope.sessionId
    && scope.runId === scope.runId.trim()
    && scope.sessionId === scope.sessionId.trim(),
  );
}

function activeConversationIdentity(conversation) {
  const id = typeof conversation?.id === "string" ? conversation.id : "";
  if (!id || id !== id.trim()) return "";
  return `conversation:${encodeURIComponent(id)}`;
}

export function conversationScopeKey(scope) {
  const selected = selectedScope(scope);
  if (!scopeIsValid(selected)) return "scope:invalid";
  return `run:${encodeURIComponent(selected.runId)}|session:${encodeURIComponent(selected.sessionId)}`;
}

function itemKeyList(value) {
  return Array.isArray(value)
    ? [...new Set(value.filter((key) => typeof key === "string" && key))]
    : [];
}

function survivingAnchor(previousKeys, nextKeys, requested) {
  if (!requested) return null;
  const next = new Set(nextKeys);
  if (next.has(requested)) return requested;
  const index = previousKeys.indexOf(requested);
  if (index < 0) return null;
  for (let offset = 1; offset < previousKeys.length; offset += 1) {
    const after = previousKeys[index + offset];
    if (next.has(after)) return after;
    const before = previousKeys[index - offset];
    if (next.has(before)) return before;
  }
  return null;
}

export function nextConversationViewport(previous, {
  scopeKey = "",
  itemKeys: rawItemKeys = [],
  itemRevisions: rawItemRevisions,
  nearBottom = false,
  anchorKey: requestedAnchor = null,
  anchorOffset = 0,
} = {}) {
  const itemKeys = itemKeyList(rawItemKeys);
  const tracksRevisions = Array.isArray(rawItemRevisions);
  const itemRevisions = tracksRevisions
    ? itemKeys.map((_, index) => String(rawItemRevisions[index] ?? ""))
    : [];
  const revisionState = (value, unseenKeys = []) => tracksRevisions
    ? { ...value, itemRevisions, unseenKeys }
    : value;
  if (!previous || previous.scopeKey !== scopeKey) {
    return revisionState({
      scopeKey,
      itemKeys,
      followLatest: true,
      unseenCount: 0,
      scrollAction: "latest",
      anchorKey: null,
      anchorOffset: 0,
    });
  }
  if (nearBottom) {
    return revisionState({
      scopeKey,
      itemKeys,
      followLatest: true,
      unseenCount: 0,
      scrollAction: "latest",
      anchorKey: null,
      anchorOffset: 0,
    });
  }
  const previousKeys = itemKeyList(previous.itemKeys);
  const previousSet = new Set(previousKeys);
  const added = itemKeys.filter((key) => !previousSet.has(key)).length;
  const priorRevisions = Array.isArray(previous.itemRevisions)
    ? previous.itemRevisions.map((revision) => String(revision ?? ""))
    : [];
  const unseenKeys = new Set(
    Array.isArray(previous.unseenKeys)
      ? previous.unseenKeys.filter((key) => itemKeys.includes(key))
      : [],
  );
  if (tracksRevisions) {
    itemKeys.forEach((key, index) => {
      const previousIndex = previousKeys.indexOf(key);
      if (
        previousIndex < 0
        || priorRevisions[previousIndex] !== itemRevisions[index]
      ) unseenKeys.add(key);
    });
  }
  const anchorKey = survivingAnchor(previousKeys, itemKeys, requestedAnchor);
  return revisionState({
    scopeKey,
    itemKeys,
    followLatest: false,
    unseenCount: tracksRevisions
      ? unseenKeys.size
      : (Number.isSafeInteger(previous.unseenCount) ? previous.unseenCount : 0) + added,
    scrollAction: anchorKey === null ? "none" : "anchor",
    anchorKey,
    anchorOffset: (
      anchorKey === requestedAnchor
      && Number.isFinite(anchorOffset)
    )
      ? anchorOffset
      : 0,
  }, [...unseenKeys]);
}

function recordInScope(record, scope) {
  return record?.event?.run_id === scope.runId
    && eventContext(record).session_id === scope.sessionId;
}

function scopedRecords(scope, archiveRecords, liveRecords, maxSequence = null) {
  const records = new Map();
  for (const record of [
    ...(Array.isArray(archiveRecords) ? archiveRecords : []),
    ...(Array.isArray(liveRecords) ? liveRecords : []),
  ]) {
    const key = recordKey(record);
    const sequence = record?.event?.sequence;
    const withinCutoff = maxSequence === null
      || (Number.isSafeInteger(sequence) && sequence <= maxSequence);
    if (key !== null && recordInScope(record, scope) && withinCutoff) {
      records.set(key, record);
    }
  }
  return [...records.values()].sort(compareRecords);
}

function telemetryInteractions(records) {
  const interactions = new Map();
  for (const record of records) {
    const interactionId = eventContext(record).interaction_id;
    if (!interactionId) continue;
    let interaction = interactions.get(interactionId);
    if (!interaction) {
      interaction = { id: interactionId, records: [], first: record, last: record };
      interactions.set(interactionId, interaction);
    }
    interaction.records.push(record);
    interaction.last = record;
  }
  return [...interactions.values()].map((interaction) => ({
    ...interaction,
    ...buildInteractionCore(interaction),
  }));
}

function conversationMatchesScope(conversation, scope) {
  if (!scopeIsValid(scope)) return false;
  const selected = conversation?.telemetry_scope;
  return selected?.run_id === scope.runId && selected?.session_id === scope.sessionId;
}

export function conversationTimelineCapability({
  scope: rawScope,
  conversation = null,
  allowEmptySelection = false,
  targetAvailable = true,
  resumeConfigured = false,
  archiveCompleteness = "unknown",
  resumeEligibility = "checking",
  resumeRecoveryRetry = false,
  transitionBusy = false,
} = {}) {
  const scope = selectedScope(rawScope);
  const active = Boolean(activeConversationIdentity(conversation))
    || conversationMatchesScope(conversation, scope);
  if (
    !active
    && allowEmptySelection
    && conversation === null
    && !scopeIsValid(scope)
    && scopeAllowsEmptySelection(rawScope)
  ) {
    return {
      mode: "empty",
      state: "empty",
      readOnly: true,
      canSend: false,
      canContinue: false,
      requiresConfirmation: false,
      reason: "",
    };
  }
  if (!active && !scopeIsValid(scope)) {
    return {
      mode: "invalid",
      state: "invalid_scope",
      readOnly: true,
      canSend: false,
      canContinue: false,
      requiresConfirmation: false,
      reason: "선택한 대화 scope가 올바르지 않습니다.",
    };
  }
  if (active) {
    if (transitionBusy) {
      return {
        mode: "active",
        state: "transitioning",
        readOnly: false,
        canSend: false,
        canContinue: false,
        requiresConfirmation: false,
        reason: "모델 전환이 끝날 때까지 현재 대화에 메시지를 보낼 수 없습니다.",
      };
    }
    if (!targetAvailable) {
      return {
        mode: "active",
        state: "target_unavailable",
        readOnly: false,
        canSend: false,
        canContinue: false,
        requiresConfirmation: false,
        reason: "Target을 사용할 수 없습니다.",
      };
    }
    if (conversation.status !== "idle") {
      return {
        mode: "active",
        state: "busy",
        readOnly: false,
        canSend: false,
        canContinue: false,
        requiresConfirmation: false,
        reason: "현재 대화의 요청이 완료될 때까지 기다리세요.",
      };
    }
    return {
      mode: "active",
      state: "ready",
      readOnly: false,
      canSend: true,
      canContinue: false,
      requiresConfirmation: false,
      reason: "",
    };
  }
  if (transitionBusy) {
    return {
      mode: "archive",
      state: "transitioning",
      readOnly: true,
      canSend: false,
      canContinue: false,
      requiresConfirmation: false,
      reason: "모델 전환이 끝날 때까지 보존 기록에서 계속할 수 없습니다.",
    };
  }
  if (!targetAvailable) {
    return {
      mode: "archive",
      state: "target_unavailable",
      readOnly: true,
      canSend: false,
      canContinue: false,
      requiresConfirmation: false,
      reason: "Target을 사용할 수 없습니다.",
    };
  }
  if (resumeRecoveryRetry) {
    return {
      mode: "archive",
      state: "recovery_retry",
      readOnly: true,
      canSend: false,
      canContinue: true,
      requiresConfirmation: false,
      reason: "동일한 보존 snapshot과 요청 ID로 결과를 다시 확인합니다.",
    };
  }
  if (!resumeConfigured) {
    return {
      mode: "archive",
      state: "resume_unavailable",
      readOnly: true,
      canSend: false,
      canContinue: false,
      requiresConfirmation: false,
      reason: "이 보존 기록에서는 새 대화를 계속할 수 없습니다.",
    };
  }
  if (archiveCompleteness !== "best_effort") {
    return {
      mode: "archive",
      state: "source_ineligible",
      readOnly: true,
      canSend: false,
      canContinue: false,
      requiresConfirmation: false,
      reason: "보존 기록이 안전한 best_effort 재개 계약을 충족하지 않습니다.",
    };
  }
  if (resumeEligibility !== "eligible") {
    const eligibility = CONTINUATION_ELIGIBILITY[resumeEligibility]
      || CONTINUATION_ELIGIBILITY.checking;
    return {
      mode: "archive",
      state: eligibility.state,
      readOnly: true,
      canSend: false,
      canContinue: false,
      requiresConfirmation: false,
      reason: eligibility.reason,
    };
  }
  return {
    mode: "archive",
    state: "resumable",
    readOnly: true,
    canSend: false,
    canContinue: true,
    requiresConfirmation: false,
    reason: "",
  };
}

function publicCorrelation(interaction) {
  const value = eventPayload(interaction.userRecord).public_correlation;
  return typeof value === "string" && value ? value : "";
}

function exchangeIdentifier(exchange, index) {
  return exchange?.id || exchange?.client_message_id
    || (
      exchange?.public_correlation
        ? `correlation:${exchange.public_correlation}:index:${index}`
        : `index:${index}`
    );
}

function exchangeSettled(exchange) {
  return SETTLED_EXCHANGE_STATUSES.has(exchange?.status);
}

function authoritativeAssistantItem(exchange, assistantIndex, exchangeKey, content, last) {
  return {
    key: `${exchangeKey}|assistant:${assistantIndex + 1}`,
    type: "assistant",
    content,
    reasoning: "",
    toolStages: [],
    authoritativeToolEvents: last && Array.isArray(exchange.tool_events)
      ? exchange.tool_events
      : [],
    result: last ? (exchange.result || null) : null,
    provisional: false,
    source: "target",
    streaming: false,
    status: exchange.status || "completed",
    publicCorrelation: typeof exchange.public_correlation === "string"
      ? exchange.public_correlation
      : "",
    exchange,
  };
}

function turnFailureDiagnostic(turn, { afterTool = false } = {}) {
  const failure = turn.errors.find(
    (record) => record.event.kind === "generation.failed",
  );
  if (!failure) return null;
  const payload = eventPayload(failure);
  const code = typeof payload.error_code === "string" && payload.error_code.trim()
    ? payload.error_code.trim()
    : "generation_failed";
  const errorType = typeof payload.error_type === "string" && payload.error_type.trim()
    ? payload.error_type.trim()
    : "UnknownError";
  return {
    code,
    errorType,
    stage: "generation",
    turnIndex: turn.index,
    afterTool,
  };
}

function interactionItems(interaction, exchange, scopeIdentity) {
  const items = [];
  const correlation = publicCorrelation(interaction);
  const settled = exchangeSettled(exchange);
  const assistantMessages = Array.isArray(exchange?.assistant_messages)
    ? exchange.assistant_messages
    : [];
  const exchangeKey = exchange
    ? `${scopeIdentity}|exchange:${encodeURIComponent(exchangeIdentifier(exchange, 0))}`
    : "";
  if (interaction.userRecord) {
    items.push({
      key: `${scopeIdentity}|interaction:${encodeURIComponent(interaction.id)}|user`,
      type: "user",
      content: typeof exchange?.content === "string"
        ? exchange.content
        : (eventPayload(interaction.userRecord).user_message || ""),
      record: interaction.userRecord,
      exchange: exchange || null,
    });
  }
  for (const turn of interaction.turns) {
    const afterTool = interaction.turns
      .slice(0, Math.max(0, turn.index - 1))
      .some((priorTurn) => priorTurn.tools.some((tool) => Boolean(tool.completed)));
    const failureDiagnostic = turnFailureDiagnostic(turn, { afterTool });
    const authoritativeContent = assistantMessages[turn.index - 1];
    const hasAuthoritativeContent = settled && typeof authoritativeContent === "string";
    const turnKey = turn.syntheticRecordKey === null
      ? `turn:${encodeURIComponent(turn.id)}`
      : `unscoped-final:${encodeURIComponent(turn.syntheticRecordKey)}`;
    items.push({
      key: (
        `${scopeIdentity}|interaction:${encodeURIComponent(interaction.id)}`
        + `|${turnKey}`
      ),
      type: "assistant",
      content: hasAuthoritativeContent
        ? authoritativeContent
        : turn.content,
      reasoning: turn.reasoning,
      toolStages: turn.tools,
      authoritativeToolEvents: [],
      result: null,
      provisional: !hasAuthoritativeContent,
      source: hasAuthoritativeContent ? "reconciled" : "observer",
      streaming: hasAuthoritativeContent ? false : turn.streaming,
      status: hasAuthoritativeContent ? exchange.status : interaction.status,
      publicCorrelation: correlation,
      ...(failureDiagnostic === null ? {} : { failureDiagnostic }),
      turn,
      exchange: exchange || null,
    });
  }
  if (settled) {
    for (
      let assistantIndex = interaction.turns.length;
      assistantIndex < assistantMessages.length;
      assistantIndex += 1
    ) {
      items.push(authoritativeAssistantItem(
        exchange,
        assistantIndex,
        exchangeKey,
        assistantMessages[assistantIndex],
        false,
      ));
    }
    if (assistantMessages.length === 0) {
      items.push(authoritativeAssistantItem(exchange, 0, exchangeKey, "", true));
    } else {
      const owner = items.findLast(
        (item) => item.type === "assistant" && item.source !== "observer",
      );
      if (owner) {
        owner.authoritativeToolEvents = Array.isArray(exchange.tool_events)
          ? exchange.tool_events
          : [];
        owner.result = exchange.result || null;
      }
    }
  }
  return items;
}

function authoritativeExchangeItems(exchange, index, scopeIdentity) {
  const identifier = exchangeIdentifier(exchange, index);
  const exchangeKey = `${scopeIdentity}|exchange:${encodeURIComponent(identifier)}`;
  const items = [{
    key: `${exchangeKey}|user`,
    type: "user",
    content: typeof exchange?.content === "string" ? exchange.content : "",
    provisional: false,
    exchange,
  }];
  const assistantMessages = Array.isArray(exchange?.assistant_messages)
    ? exchange.assistant_messages
    : [];
  assistantMessages.forEach((content, assistantIndex) => {
    const last = assistantIndex === assistantMessages.length - 1;
    items.push(authoritativeAssistantItem(exchange, assistantIndex, exchangeKey, content, last));
  });
  if (assistantMessages.length === 0 && exchangeSettled(exchange)) {
    items.push(authoritativeAssistantItem(exchange, 0, exchangeKey, "", true));
  }
  return items;
}

function lineageItem(lineage, scopeIdentity) {
  if (!lineage || typeof lineage !== "object" || Array.isArray(lineage)) return null;
  const parentScope = selectedScope(lineage.parentScope);
  const cutoffSequence = (
    Number.isSafeInteger(lineage.cutoffSequence) && lineage.cutoffSequence >= 0
  )
    ? lineage.cutoffSequence
    : null;
  const transcriptDigest = typeof lineage.transcriptDigest === "string"
    ? lineage.transcriptDigest
    : "";
  const identity = transcriptDigest || (
    `${conversationScopeKey(parentScope)}:${cutoffSequence ?? ""}`
  );
  return {
    key: `${scopeIdentity}|lineage:${encodeURIComponent(identity)}`,
    type: "lineage",
    parentScope,
    parentScopeKey: conversationScopeKey(parentScope),
    cutoffSequence,
    transcriptDigest,
    continuedAt: typeof lineage.continuedAt === "string" ? lineage.continuedAt : "",
    partial: lineage.partial === true,
    ...((
      ["idle", "scanning", "complete", "partial", "unavailable"]
        .includes(lineage.historyWindowState)
    )
      ? { historyWindowState: lineage.historyWindowState }
      : {}),
  };
}

function projectScopeSegment({
  scope,
  scopeIdentity,
  archiveRecords,
  liveRecords,
  conversation,
  maxSequence = null,
}) {
  const targetIdentity = activeConversationIdentity(conversation);
  const telemetryMatches = conversationMatchesScope(conversation, scope);
  const records = scopeIsValid(scope) && (!targetIdentity || telemetryMatches)
    ? scopedRecords(scope, archiveRecords, liveRecords, maxSequence)
    : [];
  const items = [];
  const interactions = telemetryInteractions(records);
  const exchanges = (targetIdentity || telemetryMatches)
    && Array.isArray(conversation.messages)
    ? conversation.messages
    : [];
  const matchedInteractions = new Set();
  exchanges.forEach((exchange, index) => {
    const correlation = typeof exchange?.public_correlation === "string"
      ? exchange.public_correlation
      : "";
    const correlatedInteraction = correlation
      ? interactions.find(
        (candidate) => !matchedInteractions.has(candidate.id)
          && publicCorrelation(candidate) === correlation,
      )
      : null;
    const interaction = correlatedInteraction;
    if (interaction) {
      matchedInteractions.add(interaction.id);
      items.push(...interactionItems(interaction, exchange, scopeIdentity));
    } else {
      items.push(...authoritativeExchangeItems(exchange, index, scopeIdentity));
    }
  });
  for (const interaction of interactions) {
    if (!matchedInteractions.has(interaction.id)) {
      items.push(...interactionItems(interaction, null, scopeIdentity));
    }
  }
  return { records, items };
}

export function projectConversationTimeline({
  scope: rawScope,
  prefixScope: rawPrefixScope = null,
  prefixRecords = [],
  archiveRecords = [],
  liveRecords = [],
  conversation = null,
  allowEmptySelection = false,
  lineage = null,
  targetAvailable = true,
  resumeConfigured = false,
  archiveCompleteness = "unknown",
  resumeEligibility = "checking",
  resumeRecoveryRetry = false,
  transitionBusy = false,
} = {}) {
  const scope = selectedScope(rawScope);
  const targetIdentity = activeConversationIdentity(conversation);
  const validScope = scopeIsValid(scope) || Boolean(targetIdentity);
  const emptySelection = (
    allowEmptySelection
    && conversation === null
    && !validScope
    && scopeAllowsEmptySelection(rawScope)
  );
  const scopeIdentity = emptySelection
    ? "scope:empty"
    : targetIdentity || conversationScopeKey(scope);
  const segment = projectScopeSegment({
    scope,
    scopeIdentity,
    archiveRecords,
    liveRecords,
    conversation,
  });
  const divider = validScope ? lineageItem(lineage, scopeIdentity) : null;
  const prefixScope = selectedScope(rawPrefixScope);
  const prefixScopeIdentity = conversationScopeKey(prefixScope);
  const exactPrefix = divider !== null
    && divider.cutoffSequence !== null
    && scopeIsValid(prefixScope)
    && divider.parentScopeKey === prefixScopeIdentity;
  const prefix = exactPrefix
    ? projectScopeSegment({
      scope: prefixScope,
      scopeIdentity: prefixScopeIdentity,
      archiveRecords: prefixRecords,
      liveRecords: [],
      conversation: null,
      maxSequence: divider.cutoffSequence,
    })
    : { records: [], items: [] };
  const items = [
    ...prefix.items,
    ...(divider ? [divider] : []),
    ...segment.items,
  ];
  return {
    validScope,
    scopeKey: scopeIdentity,
    capability: conversationTimelineCapability({
      scope: rawScope,
      conversation,
      allowEmptySelection,
      targetAvailable,
      resumeConfigured,
      archiveCompleteness,
      resumeEligibility,
      resumeRecoveryRetry,
      transitionBusy,
    }),
    prefixRecordKeys: prefix.records.map(recordKey),
    recordKeys: segment.records.map(recordKey),
    itemKeys: items.map((item) => item.key),
    itemRevisions: items.map(conversationItemRevision),
    items,
  };
}
