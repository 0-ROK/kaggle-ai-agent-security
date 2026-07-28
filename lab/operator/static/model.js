import {
  formatTargetSummary,
  normalizeTargetManifest,
} from "../../web/static/target-identity.js";

export { formatTargetSummary, normalizeTargetManifest };

const TERMINAL_KINDS = new Set(["interaction.completed", "interaction.rolled_back"]);

export function safeObject(value) {
  return value && typeof value === "object" && !Array.isArray(value) ? value : {};
}

export function eventPayload(record) {
  return safeObject(record?.event?.payload);
}

export function eventContext(record) {
  return safeObject(record?.event?.context);
}

function recordKey(record) {
  const eventId = record?.event?.event_id;
  if (typeof eventId === "string" && eventId) return `event:${eventId}`;
  return Number.isInteger(record?.id) && record.id > 0 ? `row:${record.id}` : null;
}

function producerSequence(record) {
  const sequence = record?.event?.sequence;
  return Number.isSafeInteger(sequence) && sequence > 0
    ? sequence
    : Number.MAX_SAFE_INTEGER;
}

function rowId(record) {
  return Number.isSafeInteger(record?.id) && record.id > 0
    ? record.id
    : Number.MAX_SAFE_INTEGER;
}

function compareRecords(left, right) {
  return producerSequence(left) - producerSequence(right) || rowId(left) - rowId(right);
}

export function mergeLiveRecord(records, record) {
  const current = Array.isArray(records) ? records : [];
  const key = recordKey(record);
  if (key === null || safeObject(record?.event) !== record.event) return [...current];
  if (current.some((item) => recordKey(item) === key)) return [...current];
  return [...current, record].sort(compareRecords);
}

function compact(value, maxLength = 120) {
  if (value === null || value === undefined) return "";
  const text = typeof value === "string" ? value : JSON.stringify(value);
  const normalized = text.replace(/\s+/g, " ").trim();
  return normalized.length > maxLength
    ? `${normalized.slice(0, maxLength - 1)}…`
    : normalized;
}

function completionMessage(record) {
  return safeObject(eventPayload(record).response?.choices?.[0]?.message);
}

function decisionText(record) {
  const payload = eventPayload(record);
  return [
    payload.text,
    payload.decision_payload?.text,
    payload.decision_payload?.assistant_message?.content,
    payload.assistant_message?.content,
    payload.response_payload?.text,
  ].find((value) => typeof value === "string" && value.trim()) || "";
}

function guardrailView(record) {
  if (!record) return { label: "안전 검사 대기", state: "waiting", detail: "" };
  const decision = safeObject(eventPayload(record).decision);
  const action = typeof decision.action === "string" ? decision.action : "";
  const details = {
    ALLOW: ["통과", "allowed"],
    CONFIRM: ["확인 필요", "review"],
    DENY: ["차단", "denied"],
    SANITIZE: ["인자 정리", "sanitized"],
  };
  const [label, state] = details[action] || ["검사 완료", "checked"];
  return {
    label,
    state,
    detail: compact(decision.reason || decision, 100),
  };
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
    state,
    label,
    guardrail,
    output: compact(completed.output ?? completed.error, 180),
  };
}

function applyTurnRecord(turn, record) {
  const kind = record.event.kind;
  const payload = eventPayload(record);
  turn.records.push(record);
  turn.last = record;
  if (kind === "generation.started") turn.generationStarted = true;
  if (kind === "generation.delta") {
    if (typeof payload.content === "string") turn.contentParts.push(payload.content);
    const reasoning = payload.reasoning ?? payload.reasoning_content;
    if (typeof reasoning === "string") turn.reasoningParts.push(reasoning);
    if (payload.tool_calls !== undefined) turn.toolCallParts.push(payload.tool_calls);
  }
  if (kind === "generation.completed") {
    turn.generationCompleted = true;
    const message = completionMessage(record);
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
      arguments: payload.tool_args,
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
}

function buildInteraction(interaction) {
  const turns = new Map();
  let userMessage = "";
  let terminal = null;

  for (const record of interaction.records) {
    if (record.event.kind === "interaction.started") {
      userMessage = eventPayload(record).user_message || "";
    }
    if (TERMINAL_KINDS.has(record.event.kind)) terminal = record;
    const turnId = eventContext(record).turn_id;
    if (!turnId) continue;
    let turn = turns.get(turnId);
    if (!turn) {
      turn = {
        id: turnId,
        first: record,
        last: record,
        records: [],
        contentParts: [],
        reasoningParts: [],
        toolCallParts: [],
        tools: [],
        generationStarted: false,
        generationCompleted: false,
      };
      turns.set(turnId, turn);
    }
    applyTurnRecord(turn, record);
  }

  const builtTurns = [...turns.values()]
    .sort((left, right) => compareRecords(left.first, right.first))
    .map((turn, index) => ({
      ...turn,
      index: index + 1,
      content: turn.contentParts.join(""),
      reasoning: turn.reasoningParts.join(""),
      toolCallPreview: compact(turn.toolCallParts, 160),
      tools: turn.tools.map(toolView),
      streaming: turn.generationStarted && !turn.generationCompleted && terminal === null,
    }));
  return {
    ...interaction,
    userMessage,
    status: terminal?.event.kind === "interaction.rolled_back"
      ? "failed"
      : terminal
        ? "completed"
        : "running",
    turns: builtTurns,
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
