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

export { formatTargetSummary, normalizeTargetManifest };
export { eventContext, eventPayload, safeObject };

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
