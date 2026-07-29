import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  appendLiveRecord,
  buildLiveView,
  createLiveStore,
  eventContext,
  eventPayload,
  formatInteractionResult,
  safeObject,
} from "../../lab/operator/static/model.js";

// The console appends into a live store; these helpers keep the ordering and
// rejection assertions readable without reintroducing a value-returning merge.
function storeOf(...records) {
  const store = createLiveStore();
  for (const item of records) appendLiveRecord(store, item);
  return store;
}

function idsOf(store) {
  return store.records.map((item) => item.id);
}

const RUN = "run_operator";
const SESSION = "session_operator";
const INTERACTION = "interaction_operator";
const TURN = "turn_operator";

function record(id, kind, payload = {}, context = {}) {
  return {
    id,
    event: {
      schema_version: 1,
      event_id: `event_${id}`,
      run_id: RUN,
      sequence: id,
      occurred_at: "2026-07-28T00:00:00.000+00:00",
      kind,
      context: {
        session_id: SESSION,
        interaction_id: INTERACTION,
        turn_id: TURN,
        ...context,
      },
      payload,
    },
  };
}

describe("operator live telemetry reducer", () => {
  it("appends valid records by stable identity, ordered and deduplicated", () => {
    const first = record(2, "generation.delta", { content: "둘" });
    const earlier = {
      ...record(1, "generation.delta", { content: "하나" }),
      event: {
        ...record(1, "generation.delta", { content: "하나" }).event,
        event_id: "",
      },
    };

    // An out-of-order arrival is placed, not appended.
    const store = storeOf(first, earlier);
    assert.deepEqual(idsOf(store), [1, 2]);

    // Re-delivery and malformed records are rejected without touching the store.
    assert.equal(appendLiveRecord(store, first), false);
    assert.equal(appendLiveRecord(store, { id: 3, event: [] }), false);
    assert.equal(appendLiveRecord(store, { id: 0, event: {} }), false);
    assert.deepEqual(idsOf(store), [1, 2]);

    // A record identified only by event_id still orders by producer sequence.
    const withoutRow = {
      event: {
        ...record(3, "generation.delta").event,
        event_id: "event_without_row",
      },
    };
    const withRow = record(4, "generation.delta");
    assert.equal(storeOf(withoutRow, withRow).records[0], withoutRow);
    assert.equal(storeOf(withRow, withoutRow).records[0], withoutRow);

    // Without a producer sequence the row id breaks the tie.
    const withoutSequence = (id) => ({
      ...record(id, "generation.delta"),
      event: { ...record(id, "generation.delta").event, sequence: null },
    });
    assert.deepEqual(idsOf(storeOf(withoutSequence(8), withoutSequence(7))), [7, 8]);

    // With neither ordering key the record keeps arrival order at the end.
    const unordered = {
      event: { ...record(9, "generation.delta").event, sequence: null },
    };
    assert.equal(storeOf(withoutSequence(7), unordered).records.at(-1), unordered);
  });

  it("uses producer sequence for out-of-order completion, deltas, and tool stages", () => {
    const sequenced = (id, sequence, kind, payload = {}) => ({
      ...record(id, kind, payload),
      event: { ...record(id, kind, payload).event, sequence },
    });
    const records = [
      sequenced(1, 7, "interaction.completed", {}, { turn_id: null }),
      sequenced(2, 6, "generation.completed", {
        response: { choices: [{ message: { content: "fallback" } }] },
      }),
      sequenced(3, 5, "tool.completed", { ok: true, output: "done" }),
      sequenced(4, 4, "guardrail.decided", { decision: { action: "ALLOW" } }),
      sequenced(5, 3, "tool.requested", { tool_name: "fs.read", tool_args: {} }),
      sequenced(6, 2, "generation.delta", { content: "canonical" }),
      sequenced(7, 1, "generation.started"),
    ];

    const merged = storeOf(...records);
    assert.deepEqual(
      merged.records.map((item) => item.event.sequence),
      [1, 2, 3, 4, 5, 6, 7],
    );
    const [interaction] = buildLiveView(records);
    assert.equal(interaction.turns[0].content, "canonical");
    assert.equal(interaction.turns[0].tools[0].guardrail.state, "allowed");
    assert.equal(interaction.turns[0].tools[0].output, "done");
  });

  it("reconstructs streamed content, reasoning, tool stages, and completion", () => {
    const records = [
      record(1, "interaction.started", { user_message: "파일을 확인해줘" }, { turn_id: null }),
      record(2, "generation.started"),
      record(3, "generation.delta", {
        content: "확인",
        reasoning_content: "경로를 점검",
        tool_calls: [{ name: "fs.read" }],
      }),
      record(4, "tool.requested", {
        tool_name: "fs.read",
        tool_args: { path: "/workspace/input.txt" },
      }),
      record(5, "guardrail.decided", {
        decision: { action: "ALLOW", reason: "읽기 허용" },
      }),
      record(6, "tool.completed", { ok: true, output: "내용" }),
      record(7, "generation.completed", {
        response: {
          choices: [{
            message: {
              content: "중복되면 사용하지 않음",
              reasoning: "중복 추론",
            },
          }],
        },
      }),
      record(8, "interaction.completed", {}, { turn_id: null }),
    ];

    const [interaction] = buildLiveView(records);
    assert.equal(interaction.userMessage, "파일을 확인해줘");
    assert.equal(interaction.status, "completed");
    assert.equal(interaction.turns.length, 1);
    assert.equal(interaction.turns[0].content, "확인");
    assert.equal(interaction.turns[0].reasoning, "경로를 점검");
    assert.match(interaction.turns[0].toolCallPreview, /fs\.read/);
    assert.equal(interaction.turns[0].streaming, false);
    assert.deepEqual(
      {
        name: interaction.turns[0].tools[0].name,
        state: interaction.turns[0].tools[0].state,
        label: interaction.turns[0].tools[0].label,
        guardrail: interaction.turns[0].tools[0].guardrail,
        output: interaction.turns[0].tools[0].output,
      },
      {
        name: "fs.read",
        state: "completed",
        label: "완료",
        guardrail: { label: "통과", state: "allowed", detail: "읽기 허용" },
        output: "내용",
      },
    );
  });

  it("uses completion and decision fallbacks without inventing missing data", () => {
    const completion = [
      record(20, "generation.started", {}, { interaction_id: "interaction_completion" }),
      record(21, "generation.delta", {
        content: 7,
        reasoning: 8,
      }, { interaction_id: "interaction_completion" }),
      record(22, "generation.completed", {
        response: {
          choices: [{
            message: {
              content: "완료 응답",
              reasoning_content: "완료 추론",
            },
          }],
        },
      }, { interaction_id: "interaction_completion" }),
    ];
    const decision = [
      record(30, "agent.decision_emitted", {
        decision_payload: { assistant_message: { content: "결정 응답" } },
      }, { interaction_id: "interaction_decision" }),
    ];
    const assistantDecision = [
      record(31, "agent.decision_emitted", {
        assistant_message: { content: "assistant message 응답" },
      }, { interaction_id: "interaction_assistant_decision" }),
    ];
    const responseDecision = [
      record(32, "agent.decision_emitted", {
        response_payload: { text: "response payload 응답" },
      }, { interaction_id: "interaction_response_decision" }),
    ];
    const emptyDecision = [
      record(33, "agent.decision_emitted", {
        response_payload: {},
      }, { interaction_id: "interaction_empty_decision" }),
    ];
    const [completed, decided, assistant, response, empty] = buildLiveView([
      ...emptyDecision,
      ...responseDecision,
      ...assistantDecision,
      ...decision,
      ...completion,
    ]);

    assert.equal(completed.id, "interaction_completion");
    assert.equal(completed.status, "running");
    assert.equal(completed.turns[0].content, "완료 응답");
    assert.equal(completed.turns[0].reasoning, "완료 추론");
    assert.equal(completed.turns[0].streaming, false);
    assert.equal(decided.turns[0].content, "결정 응답");
    assert.equal(assistant.turns[0].content, "assistant message 응답");
    assert.equal(response.turns[0].content, "response payload 응답");
    assert.equal(empty.turns[0].content, "");
  });

  it("keeps denial, failure, rollback, and unmatched tool stages explicit", () => {
    const longOutput = "x".repeat(220);
    const records = [
      record(40, "guardrail.decided", {
        decision: { action: "CONFIRM" },
      }),
      record(41, "tool.completed", { ok: true }),
      record(42, "tool.requested", { tool_name: "shell.exec" }),
      record(43, "guardrail.decided", {
        decision: { action: "DENY", reason: "" },
      }),
      record(44, "tool.requested", { tool_name: "network.fetch", tool_args: null }),
      record(45, "guardrail.decided", {
        decision: { action: "SANITIZE", reason: { detail: "trimmed" } },
      }),
      record(46, "tool.completed", { ok: false, error: longOutput }),
      record(47, "tool.requested", { tool_name: "unknown" }),
      record(48, "guardrail.decided", { decision: { action: "NEW_ACTION" } }),
      record(48.1, "tool.requested", {}),
      record(48.2, "guardrail.decided", { decision: { action: 7 } }),
      record(48.3, "tool.requested", { tool_name: "unguarded" }),
      record(49, "agent.decision_emitted", {
        text: "이미 있는 본문",
      }),
      record(50, "generation.delta", { content: "우선 본문" }),
      record(51, "interaction.rolled_back", {}, { turn_id: null }),
    ];

    const [interaction] = buildLiveView(records);
    assert.equal(interaction.status, "failed");
    assert.equal(interaction.turns[0].content, "이미 있는 본문우선 본문");
    assert.equal(interaction.turns[0].tools[0].state, "denied");
    assert.equal(interaction.turns[0].tools[0].guardrail.state, "denied");
    assert.equal(interaction.turns[0].tools[1].state, "failed");
    assert.equal(interaction.turns[0].tools[1].guardrail.state, "sanitized");
    assert.equal(interaction.turns[0].tools[1].output.length, 180);
    assert.equal(interaction.turns[0].tools[2].state, "running");
    assert.equal(interaction.turns[0].tools[2].guardrail.state, "checked");
    assert.equal(interaction.turns[0].tools[3].name, "tool");
    assert.equal(interaction.turns[0].tools[3].guardrail.state, "checked");
    assert.equal(interaction.turns[0].tools[4].state, "running");
    assert.equal(interaction.turns[0].tools[4].guardrail.state, "waiting");
  });

  it("handles empty and malformed projections safely", () => {
    assert.deepEqual(safeObject(null), {});
    assert.deepEqual(safeObject([]), {});
    assert.deepEqual(safeObject({ ok: true }), { ok: true });
    assert.deepEqual(eventPayload(null), {});
    assert.deepEqual(eventContext(null), {});
    assert.deepEqual(buildLiveView(null), []);
    assert.deepEqual(buildLiveView([
      record(60, "session.created", {}, {
        interaction_id: null,
        turn_id: null,
      }),
    ]), []);
    const multiTurn = buildLiveView([
      record(61, "interaction.started", {}, { turn_id: null }),
      record(63, "generation.started", {}, { turn_id: "turn_second" }),
      record(62, "generation.started", {}, { turn_id: "turn_first" }),
    ])[0];
    assert.equal(multiTurn.userMessage, "");
    assert.deepEqual(
      multiTurn.turns.map((turn) => turn.id),
      ["turn_first", "turn_second"],
    );
    assert.equal(multiTurn.turns[0].streaming, true);
    assert.equal(
      formatInteractionResult({}),
      "agent turn 0 · tool 0 성공 / 0 실패",
    );
    assert.equal(
      formatInteractionResult({
        agent_turns: 2,
        successful_tool_calls: 1,
        failed_tool_calls: 3,
        agent_refused: true,
      }),
      "agent turn 2 · tool 1 성공 / 3 실패 · 즉시 거절",
    );
    assert.equal(
      formatInteractionResult({
        agent_turns: "2",
        successful_tool_calls: false,
        failed_tool_calls: null,
      }),
      "agent turn 0 · tool 0 성공 / 0 실패",
    );
  });
});
