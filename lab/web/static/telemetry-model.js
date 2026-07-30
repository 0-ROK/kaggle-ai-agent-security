// Pure telemetry reconstruction shared by the Observer and Operator consoles.
// Both rebuild the same producer event stream into interactions and agent
// turns, so the rules for ordering records, folding generation deltas, and
// pairing tool stages live here exactly once.  Nothing in this file touches
// the DOM, the network, the clock, or either console's label vocabulary:
// presentation stays with the console that owns it.

const TERMINAL_KINDS = new Set(["interaction.completed", "interaction.rolled_back"]);
export function safeObject(value) {
  return value && typeof value === "object" && !Array.isArray(value) ? value : {};
}

export function eventContext(record) {
  return safeObject(record?.event?.context);
}

export function eventPayload(record) {
  return safeObject(record?.event?.payload);
}

export function isTerminalKind(kind) {
  return TERMINAL_KINDS.has(kind);
}

export function compactText(value, maxLength = 100) {
  if (value === null || value === undefined) return "";
  const text = typeof value === "string" ? value : JSON.stringify(value);
  const compact = text.replace(/\s+/g, " ").trim();
  return compact.length > maxLength ? `${compact.slice(0, maxLength - 1)}…` : compact;
}

// `compactText({})` renders "{}", which reads as data the event does not carry.
export function renderObject(value, maxLength) {
  return Object.keys(value).length ? compactText(value, maxLength) : "";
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

export function recordKey(record) {
  const eventId = record?.event?.event_id;
  if (typeof eventId === "string" && eventId) return `event:${eventId}`;
  return Number.isInteger(record?.id) && record.id > 0 ? `row:${record.id}` : null;
}

function producerSequence(record) {
  const sequence = record?.event?.sequence;
  return Number.isSafeInteger(sequence) && sequence > 0 ? sequence : Number.MAX_SAFE_INTEGER;
}

function rowId(record) {
  return Number.isSafeInteger(record?.id) && record.id > 0 ? record.id : Number.MAX_SAFE_INTEGER;
}

// The producer's own sequence is authoritative; the store's row id only breaks
// ties, because rows from concurrent producers can interleave.
export function compareRecords(left, right) {
  return producerSequence(left) - producerSequence(right) || rowId(left) - rowId(right);
}

export function messageFromCompletion(record) {
  return safeObject(eventPayload(record).response?.choices?.[0]?.message);
}

export function decisionText(record) {
  const payload = eventPayload(record);
  return [
    payload.text,
    payload.decision_payload?.text,
    payload.decision_payload?.assistant_message?.content,
    payload.assistant_message?.content,
    payload.response_payload?.text,
  ].find((value) => typeof value === "string" && value.trim()) || "";
}

// The SDK serializes guardrail decisions as {action, reason, sanitized_args}
// with action drawn from DecisionAction.  Read those fields rather than
// guessing from rendered JSON, which would let a tool argument flip a verdict.
export function guardrailDecision(record) {
  const decision = safeObject(eventPayload(record).decision);
  return {
    action: typeof decision.action === "string" ? decision.action : "",
    reason: typeof decision.reason === "string" ? decision.reason : "",
    decision,
  };
}

function newTurn(id, record, syntheticRecordKey = null) {
  return {
    id,
    syntheticRecordKey,
    records: [],
    contentParts: [],
    reasoningParts: [],
    toolCallParts: [],
    tools: [],
    errors: [],
    first: record,
    last: record,
    generationStarted: false,
    generationCompleted: false,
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
    if (payload.tool_calls !== undefined) turn.toolCallParts.push(payload.tool_calls);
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

/**
 * Rebuild one interaction's turns and lifecycle status from its records.
 *
 * A turn is only reported as streaming while its generation has started, has
 * not completed, has recorded no error, and its interaction has not reached a
 * terminal record -- any one of those means nothing further will arrive.
 */
export function buildInteractionCore(interaction) {
  const turns = new Map();
  const unscopedFinalTurnKey = {};
  let userRecord;
  let terminalRecord;

  for (const record of interaction.records) {
    const kind = record.event.kind;
    if (userRecord === undefined && kind === "interaction.started") userRecord = record;
    if (isTerminalKind(kind)) terminalRecord = record;
    const explicitTurnId = eventContext(record).turn_id;
    const payload = eventPayload(record);
    // The continuation contract permits an authoritative final decision
    // without a turn id. Preserve only that conversational fallback: folding
    // every unscoped model/tool record together would invent a tool lifecycle.
    const finalDecisionType = "type" in payload
      ? payload.type
      : safeObject(payload.decision_payload).type;
    const syntheticRecordKey = (
      !explicitTurnId
      && kind === "agent.decision_emitted"
      && finalDecisionType === "final_response"
      && decisionText(record)
    ) ? recordKey(record) : null;
    if (!explicitTurnId && syntheticRecordKey === null) continue;
    const turnKey = explicitTurnId || unscopedFinalTurnKey;
    let turn = turns.get(turnKey);
    if (!turn) {
      turn = newTurn(
        explicitTurnId || null,
        record,
        syntheticRecordKey,
      );
      turns.set(turnKey, turn);
    }
    applyRecordToTurn(turn, record);
  }

  const terminated = terminalRecord !== undefined;
  const builtTurns = [...turns.values()]
    .sort((left, right) => compareRecords(left.first, right.first))
    .map((turn, index) => ({
      ...turn,
      index: index + 1,
      content: turn.contentParts.join(""),
      reasoning: turn.reasoningParts.join(""),
      streaming: (
        turn.generationStarted
        && !turn.generationCompleted
        && turn.errors.length === 0
        && !terminated
      ),
    }));

  return {
    userRecord,
    terminalRecord,
    status: terminalRecord?.event.kind === "interaction.rolled_back"
      ? "failed"
      : terminated
        ? "completed"
        : "running",
    turns: builtTurns,
  };
}
