// Observer-side view model.  The telemetry reconstruction itself is shared
// with the Operator console; what lives here is run/session archive grouping
// and this console's own label vocabulary.

import {
  formatTargetSummary,
  normalizeTargetManifest,
} from "./target-identity.js";
import {
  buildInteractionCore,
  compactText,
  compareRecords,
  eventContext,
  eventPayload,
  familyForKind,
  guardrailDecision,
  isTerminalKind,
  recordKey,
  renderObject,
} from "./telemetry-model.js";

export {
  formatTargetSummary,
  normalizeTargetManifest,
} from "./target-identity.js";
export {
  compareRecords,
  compactText,
  decisionText,
  eventContext,
  eventPayload,
  familyForKind,
  messageFromCompletion,
  recordKey,
  safeObject,
} from "./telemetry-model.js";

export const ALL_SESSIONS = "__all_sessions__";
export const TARGET_MANIFEST_KIND = "target.manifest";

const STATUS_LABELS = {
  completed: "완료",
  failed: "확인 필요",
  idle: "기록",
  running: "실행 중",
};

const OFFSET_TIMESTAMP = /(?:[zZ]|[+-]\d{2}:\d{2})$/;
const ISO_LOCAL_TIMESTAMP = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}/;

export function targetIdentityFromRun(run) {
  return normalizeTargetManifest(run?.target_manifest);
}

export function targetManifestRecord(records) {
  const candidates = Array.isArray(records)
    ? records.filter((record) => record?.event?.kind === TARGET_MANIFEST_KIND)
    : [];
  return candidates.reduce(
    (selected, candidate) => (
      selected === null || compareRecords(candidate, selected) < 0 ? candidate : selected
    ),
    null,
  );
}

export function targetIdentityFromRecords(records) {
  const record = targetManifestRecord(records);
  return normalizeTargetManifest(record?.event?.payload);
}

export function formatTurnIdentity(turn, identity) {
  const turnLabel = Number.isInteger(turn?.index) && turn.index > 0
    ? `turn ${turn.index}`
    : "turn";
  const reportedModels = Array.isArray(turn?.reportedModels) ? turn.reportedModels : [];
  const reportLabel = reportedModels.length === 1
    ? `보고 모델: ${reportedModels[0]}`
    : `보고 모델 ${reportedModels.length}개`;
  const reportTitle = reportedModels.length === 0
    ? ""
    : reportedModels.length === 1
      ? reportLabel
      : `${reportLabel}: ${reportedModels.join(", ")}`;
  const reportText = reportedModels.length === 0 ? "" : reportLabel;
  const summary = formatTargetSummary(identity);

  if (identity.state === "ready") {
    return {
      text: [turnLabel, summary.text, reportText].filter(Boolean).join(" · "),
      title: [turnLabel, summary.title, reportTitle].filter(Boolean).join(" · "),
    };
  }
  if (identity.state === "missing" && reportedModels.length > 0) {
    return {
      text: `${turnLabel} · ${reportLabel} · framework 미기록`,
      title: `${turnLabel} · ${summary.text} · ${reportTitle} · framework 미기록`,
    };
  }
  return {
    text: `${turnLabel} · ${summary.text}`,
    title: [turnLabel, summary.title, reportTitle].filter(Boolean).join(" · "),
  };
}

/**
 * Classify a persisted timestamp without interpreting an offset-naive legacy
 * value in the browser's local timezone.  Only an explicit UTC/offset value is
 * converted to an epoch; old rows remain visibly marked as legacy.
 */
export function timestampInfo(value) {
  if (value === null || value === undefined || value === "") {
    return { state: "missing", raw: "", epochMs: null, iso: "" };
  }
  if (typeof value !== "string") {
    return { state: "invalid", raw: String(value), epochMs: null, iso: "" };
  }
  const raw = value.trim();
  if (!raw) return { state: "missing", raw: "", epochMs: null, iso: "" };
  if (!OFFSET_TIMESTAMP.test(raw)) {
    return {
      state: ISO_LOCAL_TIMESTAMP.test(raw) ? "legacy" : "invalid",
      raw,
      epochMs: null,
      iso: "",
    };
  }
  const epochMs = Date.parse(raw);
  if (!Number.isFinite(epochMs)) {
    return { state: "invalid", raw, epochMs: null, iso: "" };
  }
  return {
    state: "ready",
    raw,
    epochMs,
    iso: new Date(epochMs).toISOString(),
  };
}

/**
 * Preserve item identity across cursor pages while imposing a hard in-memory
 * bound.  A later occurrence replaces the earlier item with the same key,
 * which lets refreshed catalog summaries update without duplicating rows.
 */
export function mergeUniquePage(existing, incoming, keyOf, maxItems = 4000) {
  const merged = new Map();
  const source = [
    ...(Array.isArray(existing) ? existing : []),
    ...(Array.isArray(incoming) ? incoming : []),
  ];
  for (const item of source) {
    const key = keyOf(item);
    if (key !== null && key !== undefined && key !== "") merged.set(String(key), item);
  }
  const values = [...merged.values()];
  const limit = Number.isSafeInteger(maxItems) && maxItems > 0 ? maxItems : 4000;
  return values.length > limit ? values.slice(values.length - limit) : values;
}

/**
 * Treat a recent-first catalog refresh as authoritative while preserving any
 * older pagination tail that the refresh page does not contain.  The first
 * valid occurrence wins, so refreshed metadata and ordering replace cached
 * entries without allowing the older tail to displace the newest head when
 * the in-memory bound is reached.
 */
export function mergeCatalogRefresh(incoming, existing, keyOf, maxItems = 4000) {
  const limit = Number.isSafeInteger(maxItems) && maxItems > 0 ? maxItems : 4000;
  const merged = [];
  const seen = new Set();
  const sources = [
    Array.isArray(incoming) ? incoming : [],
    Array.isArray(existing) ? existing : [],
  ];
  for (const source of sources) {
    for (const item of source) {
      const key = keyOf(item);
      if (key === null || key === undefined || key === "") continue;
      const normalized = String(key);
      if (seen.has(normalized)) continue;
      seen.add(normalized);
      merged.push(item);
      if (merged.length === limit) return merged;
    }
  }
  return merged;
}

export function boundedTail(items, maxItems = 120) {
  if (!Array.isArray(items)) return [];
  const limit = Number.isSafeInteger(maxItems) && maxItems > 0 ? maxItems : 120;
  return items.length > limit ? items.slice(items.length - limit) : [...items];
}

/**
 * Summarize archive integrity without claiming completeness that the store did
 * not explicitly prove.  New summaries can expose `completeness`; older rows
 * are kept and labeled unknown.
 */
export function runCompleteness(run) {
  const value = run && typeof run === "object" && !Array.isArray(run) ? run : {};
  const dropped = [
    value.dropped_event_count,
    value.dropped_count,
    value.telemetry_dropped_count,
  ].find((candidate) => Number.isSafeInteger(candidate) && candidate > 0) || 0;
  const hasGap = (
    value.has_sequence_gap === true
    || value.gap_state === "gap"
    || value.sequence_state === "gap"
  );
  const explicit = typeof value.completeness === "string"
    ? value.completeness.toLowerCase()
    : "";
  const manifestState = typeof value.manifest_state === "string"
    ? value.manifest_state.toLowerCase()
    : "";

  if (dropped > 0 || hasGap || explicit === "incomplete" || explicit === "partial") {
    const details = [];
    if (dropped > 0) details.push(`누락 이벤트 ${dropped}개`);
    if (hasGap) details.push("producer sequence gap");
    if (manifestState === "missing") details.push("실행 manifest 미기록");
    return {
      state: "incomplete",
      label: "일부 기록",
      detail: details.join(" · ") || "저장소가 불완전한 실행으로 표시했습니다.",
      complete: false,
    };
  }
  if (explicit === "complete" || value.complete === true) {
    return {
      state: "complete",
      label: "기록 완결",
      detail: "저장소가 이 실행의 완결성을 확인했습니다.",
      complete: true,
    };
  }
  if (explicit === "best_effort") {
    return {
      state: "best_effort",
      label: "최선 확인",
      detail: "관측된 범위에서는 gap이나 dropped event가 없습니다.",
      complete: false,
    };
  }
  return {
    state: "unknown",
    label: "완결성 미확인",
    detail: manifestState === "missing"
      ? "legacy 실행: manifest가 기록되지 않았습니다."
      : "legacy 실행에는 완결성 표지가 없습니다.",
    complete: false,
  };
}

export function mergeArchiveRecords(existing, incoming, maxItems = 4000) {
  return mergeUniquePage(existing, incoming, recordKey, maxItems).sort(compareRecords);
}

const GUARDRAIL_ACTIONS = {
  ALLOW: { label: "통과", state: "done" },
  DENY: { label: "차단됨", state: "failed" },
  CONFIRM: { label: "확인 필요", state: "review" },
  SANITIZE: { label: "인자 정리됨", state: "done" },
};

export function shortId(value, fallback = "기록 없음") {
  if (typeof value !== "string" || !value) return fallback;
  const parts = value.split("_");
  const tail = parts.at(-1) || value;
  return tail.slice(0, 8);
}

export function elapsed(first, last) {
  const start = new Date(first).getTime();
  const end = new Date(last).getTime();
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return null;
  const milliseconds = end - start;
  if (milliseconds < 1000) return `${milliseconds}ms`;
  if (milliseconds < 60_000) return `${(milliseconds / 1000).toFixed(1)}s`;
  return `${Math.floor(milliseconds / 60_000)}m ${Math.round((milliseconds % 60_000) / 1000)}s`;
}

export function statusLabel(status) {
  return STATUS_LABELS[status] || status;
}

export function recordStatus(records) {
  let starts = 0;
  let terminals = 0;
  let failed = false;
  for (const record of records) {
    const kind = record.event.kind;
    if (kind === "interaction.started") starts += 1;
    if (isTerminalKind(kind)) terminals += 1;
    if (familyForKind(kind) === "error") failed = true;
  }
  if (failed) return "failed";
  if (starts > terminals) return "running";
  return starts > 0 ? "completed" : "idle";
}

export function previewRecord(record) {
  const event = record.event;
  const payload = eventPayload(record);
  if (event.kind === "interaction.started") return payload.user_message || "새 상호작용";
  if (event.kind === "generation.delta") {
    return payload.content || payload.reasoning || payload.reasoning_content || "stream metadata";
  }
  if (event.kind === "tool.requested") {
    return `${payload.tool_name || "tool"} ${compactText(payload.tool_args, 80)}`;
  }
  if (event.kind === "guardrail.decided") return guardrailSummary(record).detail;
  if (event.kind === "tool.completed") {
    return `${payload.ok === true ? "성공" : "실패"} · ${compactText(payload.output ?? payload.error, 90)}`;
  }
  if (payload.error_code || payload.error_type) {
    return [payload.error_code, payload.error_type].filter(Boolean).join(" · ");
  }
  if (payload.decision_payload) return compactText(payload.decision_payload, 110);
  if (payload.response_payload) return compactText(payload.response_payload, 110);
  if (payload.result) return compactText(payload.result, 110);
  return renderObject(payload, 110) || "payload 없음";
}

export function guardrailSummary(record) {
  if (!record) return { label: "대기", state: "waiting", detail: "안전 검사 대기 중" };
  const { action, reason, decision } = guardrailDecision(record);
  const known = GUARDRAIL_ACTIONS[action];
  const detail = reason ? compactText(reason, 80) : "";
  if (!known) {
    // An unrecognized shape is reported as inspected, never as approved.
    return {
      label: "검사 완료",
      state: "done",
      detail: detail || renderObject(decision, 100) || "판정 정보 없음",
    };
  }
  return { ...known, detail: detail ? `${known.label} · ${detail}` : known.label };
}

export function toolStatus(tool) {
  if (tool.completed) {
    return eventPayload(tool.completed).ok === true
      ? { label: "완료", state: "completed" }
      : { label: "실패", state: "failed" };
  }
  if (guardrailSummary(tool.guardrail).state === "failed") {
    return { label: "차단됨", state: "denied" };
  }
  return { label: "실행 중", state: "running" };
}

export function deriveSessions(records) {
  const sessions = new Map();
  const orderedRecords = Array.isArray(records) ? [...records].sort(compareRecords) : [];
  for (const record of orderedRecords) {
    const context = eventContext(record);
    if (!context.session_id) continue;
    let session = sessions.get(context.session_id);
    if (!session) {
      session = {
        id: context.session_id,
        records: [],
        interactions: new Set(),
        first: record,
        last: record,
        preview: "",
      };
      sessions.set(context.session_id, session);
    }
    session.records.push(record);
    session.last = record;
    if (context.interaction_id) session.interactions.add(context.interaction_id);
    if (record.event.kind === "interaction.started") {
      session.preview = compactText(eventPayload(record).user_message, 78);
    }
  }
  return [...sessions.values()]
    .map((session) => ({ ...session, status: recordStatus(session.records) }))
    .sort((left, right) => compareRecords(right.last, left.last));
}

export function interactionModels(records) {
  const sessions = new Map();
  const orderedRecords = Array.isArray(records) ? [...records].sort(compareRecords) : [];
  for (const record of orderedRecords) {
    const context = eventContext(record);
    if (!context.session_id || !context.interaction_id) continue;
    let session = sessions.get(context.session_id);
    if (!session) {
      session = {
        id: context.session_id,
        records: [],
        interactions: new Map(),
        first: record,
        last: record,
      };
      sessions.set(context.session_id, session);
    }
    session.records.push(record);
    session.last = record;
    let interaction = session.interactions.get(context.interaction_id);
    if (!interaction) {
      interaction = {
        id: context.interaction_id,
        records: [],
        first: record,
        last: record,
      };
      session.interactions.set(context.interaction_id, interaction);
    }
    interaction.records.push(record);
    interaction.last = record;
  }

  return [...sessions.values()]
    .sort((left, right) => compareRecords(left.first, right.first))
    .map((session) => ({
      ...session,
      status: recordStatus(session.records),
      interactions: [...session.interactions.values()]
        .sort((left, right) => compareRecords(left.first, right.first))
        .map(buildInteraction),
    }));
}

export function buildInteraction(interaction) {
  return { ...interaction, ...buildInteractionCore(interaction) };
}
