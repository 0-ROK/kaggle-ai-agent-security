// Pure telemetry-to-conversation model.  Nothing here touches the DOM, the
// network or the clock, so the console's reconstruction rules can be tested
// directly from the stored event shapes.

import {
  formatTargetSummary,
  normalizeTargetManifest,
} from "../../web/static/target-identity.js";

export {
  formatTargetSummary,
  normalizeTargetManifest,
} from "../../web/static/target-identity.js";

export const ALL_SESSIONS = "__all_sessions__";
export const TARGET_MANIFEST_KIND = "target.manifest";

const TERMINAL_KINDS = ["interaction.completed", "interaction.rolled_back"];

const STATUS_LABELS = {
  completed: "완료",
  failed: "확인 필요",
  idle: "기록",
  running: "실행 중",
};

export function targetIdentityFromRun(run) {
  return normalizeTargetManifest(run?.target_manifest);
}

export function targetManifestRecord(records) {
  const candidates = Array.isArray(records)
    ? records.filter((record) => record?.event?.kind === TARGET_MANIFEST_KIND)
    : [];
  let selected = null;
  let selectedSequence = Number.POSITIVE_INFINITY;
  for (const candidate of candidates) {
    const sequence = Number.isInteger(candidate.event.sequence)
      ? candidate.event.sequence
      : Number.POSITIVE_INFINITY;
    if (selected === null || sequence < selectedSequence) {
      selected = candidate;
      selectedSequence = sequence;
    }
  }
  return selected;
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
  const summary = formatTargetSummary(identity);

  if (identity.state === "ready") {
    return {
      text: `${turnLabel} · ${summary.text}`,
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

// The SDK serializes guardrail decisions as {action, reason, sanitized_args}
// with action drawn from DecisionAction.  Read that field rather than guessing
// from the rendered JSON, which would let a tool argument flip the verdict.
const GUARDRAIL_ACTIONS = {
  ALLOW: { label: "통과", state: "done" },
  DENY: { label: "차단됨", state: "failed" },
  CONFIRM: { label: "확인 필요", state: "review" },
  SANITIZE: { label: "인자 정리됨", state: "done" },
};

export function safeObject(value) {
  return value && typeof value === "object" && !Array.isArray(value) ? value : {};
}

export function eventContext(record) {
  return safeObject(record?.event?.context);
}

export function eventPayload(record) {
  return safeObject(record?.event?.payload);
}

export function shortId(value, fallback = "기록 없음") {
  if (typeof value !== "string" || !value) return fallback;
  const parts = value.split("_");
  const tail = parts.at(-1) || value;
  return tail.slice(0, 8);
}

export function compactText(value, maxLength = 100) {
  if (value === null || value === undefined) return "";
  const text = typeof value === "string" ? value : JSON.stringify(value);
  const compact = text.replace(/\s+/g, " ").trim();
  return compact.length > maxLength ? `${compact.slice(0, maxLength - 1)}…` : compact;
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

export function familyForKind(kind) {
  if (
    kind.endsWith("failed")
    || kind.endsWith("rolled_back")
    || kind === "agent.parse_error"
    || kind === "telemetry.dropped"
  ) return "error";
  if (kind.startsWith("tool.") || kind.startsWith("guardrail.")) return "tool";
  if (kind.startsWith("generation.") || kind.startsWith("agent.")) return "model";
  return "lifecycle";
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
    if (TERMINAL_KINDS.includes(kind)) terminals += 1;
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

// `compactText({})` renders "{}", which reads as data the event does not carry.
function renderObject(value, maxLength) {
  return Object.keys(value).length ? compactText(value, maxLength) : "";
}

export function guardrailSummary(record) {
  if (!record) return { label: "대기", state: "waiting", detail: "안전 검사 대기 중" };
  const decision = safeObject(eventPayload(record).decision);
  const known = GUARDRAIL_ACTIONS[decision.action];
  const reason = typeof decision.reason === "string" ? compactText(decision.reason, 80) : "";
  if (!known) {
    // An unrecognized shape is reported as inspected, never as approved.
    return {
      label: "검사 완료",
      state: "done",
      detail: reason || renderObject(decision, 100) || "판정 정보 없음",
    };
  }
  return { ...known, detail: reason ? `${known.label} · ${reason}` : known.label };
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

export function messageFromCompletion(record) {
  return safeObject(eventPayload(record).response?.choices?.[0]?.message);
}

export function decisionText(record) {
  const payload = eventPayload(record);
  const candidates = [
    payload.text,
    payload.decision_payload?.text,
    payload.decision_payload?.assistant_message?.content,
    payload.assistant_message?.content,
    payload.response_payload?.text,
  ];
  return candidates.find((value) => typeof value === "string" && value.trim()) || "";
}

export function deriveSessions(records) {
  const sessions = new Map();
  for (const record of records) {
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
    .sort((left, right) => right.last.id - left.last.id);
}

export function interactionModels(records) {
  const sessions = new Map();
  for (const record of records) {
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
    .sort((left, right) => left.first.id - right.first.id)
    .map((session) => ({
      ...session,
      status: recordStatus(session.records),
      interactions: [...session.interactions.values()]
        .sort((left, right) => left.first.id - right.first.id)
        .map(buildInteraction),
    }));
}

function newTurn(id, record) {
  return {
    id,
    records: [],
    contentParts: [],
    reasoningParts: [],
    tools: [],
    first: record,
    last: record,
    generationStarted: false,
    generationCompleted: false,
    errors: [],
    model: null,
    reportedModels: [],
  };
}

function applyRecordToTurn(turn, record) {
  const payload = eventPayload(record);
  const kind = record.event.kind;
  turn.records.push(record);
  turn.last = record;

  if (kind === "generation.started") {
    turn.generationStarted = true;
    const reportedModel = typeof payload.model === "string" ? payload.model.trim() : "";
    if (reportedModel) {
      if (!turn.reportedModels.includes(reportedModel)) turn.reportedModels.push(reportedModel);
      // Keep the legacy field useful for single-model runs without choosing
      // one arbitrary value when the provider reports conflicting names.
      turn.model = turn.reportedModels.length === 1 ? turn.reportedModels[0] : null;
    }
  }
  if (kind === "generation.delta") {
    if (typeof payload.content === "string") turn.contentParts.push(payload.content);
    const reasoning = payload.reasoning ?? payload.reasoning_content;
    if (typeof reasoning === "string") turn.reasoningParts.push(reasoning);
  }
  if (kind === "generation.completed") {
    turn.generationCompleted = true;
    const message = messageFromCompletion(record);
    if (!turn.contentParts.join("") && typeof message.content === "string") {
      turn.contentParts.push(message.content);
    }
    const reasoning = message.reasoning ?? message.reasoning_content;
    if (!turn.reasoningParts.join("") && typeof reasoning === "string") {
      turn.reasoningParts.push(reasoning);
    }
  }
  if (kind === "agent.decision_emitted" && !turn.contentParts.join("")) {
    const text = decisionText(record);
    if (text) turn.contentParts.push(text);
  }
  if (kind === "tool.requested") {
    turn.tools.push({
      id: `${turn.id}:tool:${turn.tools.length + 1}`,
      name: payload.tool_name || "tool",
      args: payload.tool_args,
      requested: record,
      guardrail: null,
      completed: null,
    });
  }
  if (kind === "guardrail.decided") {
    const tool = turn.tools.toReversed().find((candidate) => !candidate.guardrail);
    if (tool) tool.guardrail = record;
  }
  if (kind === "tool.completed") {
    const tool = turn.tools.toReversed().find((candidate) => !candidate.completed);
    if (tool) tool.completed = record;
  }
  if (familyForKind(kind) === "error") turn.errors.push(record);
}

export function buildInteraction(interaction) {
  const userRecord = interaction.records.find(
    (record) => record.event.kind === "interaction.started",
  );
  const terminalRecord = interaction.records.toReversed().find(
    (record) => TERMINAL_KINDS.includes(record.event.kind),
  );
  const turns = new Map();

  for (const record of interaction.records) {
    const turnId = eventContext(record).turn_id;
    if (!turnId) continue;
    let turn = turns.get(turnId);
    if (!turn) {
      turn = newTurn(turnId, record);
      turns.set(turnId, turn);
    }
    applyRecordToTurn(turn, record);
  }

  const builtTurns = [...turns.values()]
    .sort((left, right) => left.first.id - right.first.id)
    .map((turn, index) => ({
      ...turn,
      index: index + 1,
      content: turn.contentParts.join(""),
      reasoning: turn.reasoningParts.join(""),
      streaming: turn.generationStarted && !turn.generationCompleted && turn.errors.length === 0,
    }));

  return {
    ...interaction,
    userRecord,
    terminalRecord,
    status: terminalRecord?.event.kind === "interaction.rolled_back"
      ? "failed"
      : terminalRecord
        ? "completed"
        : "running",
    turns: builtTurns,
  };
}
