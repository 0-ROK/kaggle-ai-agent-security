import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  ALL_SESSIONS,
  boundedTail,
  buildInteraction,
  compactText,
  decisionText,
  deriveSessions,
  elapsed,
  eventContext,
  eventPayload,
  familyForKind,
  formatTargetSummary,
  formatTurnIdentity,
  guardrailSummary,
  interactionModels,
  mergeArchiveRecords,
  mergeCatalogRefresh,
  mergeUniquePage,
  messageFromCompletion,
  normalizeTargetManifest,
  previewRecord,
  recordStatus,
  runCompleteness,
  safeObject,
  shortId,
  statusLabel,
  TARGET_MANIFEST_KIND,
  targetIdentityFromRecords,
  targetIdentityFromRun,
  targetManifestRecord,
  timestampInfo,
  toolStatus,
} from "../../lab/web/static/archive-model.js";

const SESSION = "session_1111aaaabbbb";
const INTERACTION = "interaction_2222ccccdddd";
const TURN = "turn_1_3333eeeeffff";
const itemKey = (item) => item.key;

let nextId = 0;

function record(kind, payload = {}, context = {}, occurredAt = "2026-07-27T00:00:00.000+00:00") {
  nextId += 1;
  return {
    id: nextId,
    event: {
      kind,
      occurred_at: occurredAt,
      payload,
      context: { session_id: SESSION, interaction_id: INTERACTION, turn_id: TURN, ...context },
    },
  };
}

function interactionOf(records) {
  return buildInteraction({ id: INTERACTION, records, first: records[0], last: records.at(-1) });
}

const FINGERPRINT = `sha256:${"0123456789abcdef".repeat(4)}`;

function targetManifest({
  backendAlias = "hf_transformers",
  model = {
    id: "openai/gpt-oss-20b",
    id_fingerprint: FINGERPRINT,
  },
  provider = null,
  runtime = {
    python_version: "3.12.8",
    hf: {
      transformers_version: "4.55.0",
      torch_version: "2.7.1",
    },
  },
  schemaVersion = 3,
} = {}) {
  return {
    schema_version: schemaVersion,
    backend_alias: backendAlias,
    model,
    provider,
    runtime,
  };
}

describe("event accessors", () => {
  it("treats anything but a plain object as empty", () => {
    assert.deepEqual(safeObject({ a: 1 }), { a: 1 });
    for (const value of [null, undefined, [1], "text", 7]) {
      assert.deepEqual(safeObject(value), {});
    }
    assert.deepEqual(eventContext(undefined), {});
    assert.deepEqual(eventPayload({ event: { payload: { a: 1 } } }), { a: 1 });
    assert.deepEqual(eventContext({ event: { context: { turn_id: TURN } } }), { turn_id: TURN });
  });

  it("shortens prefixed identifiers and falls back for non-strings", () => {
    assert.equal(shortId("session_0123456789abcdef"), "01234567");
    assert.equal(shortId("plain"), "plain");
    assert.equal(shortId("trailing_"), "trailing");
    assert.equal(shortId(""), "기록 없음");
    assert.equal(shortId(null, "없음"), "없음");
  });

  it("compacts whitespace and truncates with an ellipsis", () => {
    assert.equal(compactText("  a \n b  "), "a b");
    assert.equal(compactText({ a: 1 }), '{"a":1}');
    assert.equal(compactText(null), "");
    assert.equal(compactText(undefined), "");
    assert.equal(compactText("abcdef", 4), "abc…");
  });

  it("formats an elapsed span and rejects impossible ranges", () => {
    const base = "2026-07-27T00:00:00.000+00:00";
    assert.equal(elapsed(base, "2026-07-27T00:00:00.400+00:00"), "400ms");
    assert.equal(elapsed(base, "2026-07-27T00:00:02.500+00:00"), "2.5s");
    assert.equal(elapsed(base, "2026-07-27T00:01:30.000+00:00"), "1m 30s");
    assert.equal(elapsed(base, "2026-07-26T23:00:00.000+00:00"), null);
    assert.equal(elapsed("nonsense", base), null);
    assert.equal(elapsed(base, "nonsense"), null);
  });

  it("classifies persisted timestamps without inventing a timezone", () => {
    for (const missing of [null, undefined, "", "   "]) {
      assert.deepEqual(timestampInfo(missing), {
        state: "missing",
        raw: "",
        epochMs: null,
        iso: "",
      });
    }
    assert.deepEqual(timestampInfo(7), {
      state: "invalid",
      raw: "7",
      epochMs: null,
      iso: "",
    });
    assert.deepEqual(timestampInfo("2026-07-27T01:02:03.000"), {
      state: "legacy",
      raw: "2026-07-27T01:02:03.000",
      epochMs: null,
      iso: "",
    });
    assert.equal(timestampInfo("not a timestamp").state, "invalid");
    assert.equal(timestampInfo("2026-99-99T01:02:03Z").state, "invalid");
    assert.deepEqual(timestampInfo(" 2026-07-27T01:02:03+09:00 "), {
      state: "ready",
      raw: "2026-07-27T01:02:03+09:00",
      epochMs: Date.parse("2026-07-27T01:02:03+09:00"),
      iso: "2026-07-26T16:02:03.000Z",
    });
  });

  it("merges cursor pages by identity and bounds memory", () => {
    const first = { key: "a", value: 1 };
    const replacement = { key: "a", value: 2 };
    const second = { key: 2, value: 3 };
    assert.deepEqual(
      mergeUniquePage([first], [replacement, second], itemKey, 2),
      [replacement, second],
    );
    assert.deepEqual(mergeUniquePage([first], [second], itemKey, 1), [second]);
    assert.deepEqual(
      mergeUniquePage(null, [
        { key: null },
        { key: undefined },
        { key: "" },
        first,
      ], itemKey),
      [first],
    );
    const many = Array.from({ length: 121 }, (_, index) => ({ key: index }));
    assert.equal(mergeUniquePage(many, null, itemKey, 0).length, 121);
    assert.deepEqual(boundedTail([1, 2, 3], 2), [2, 3]);
    assert.deepEqual(boundedTail([1, 2], 3), [1, 2]);
    assert.deepEqual(boundedTail(null), []);
    assert.equal(boundedTail(Array.from({ length: 121 }), 0).length, 120);

    const later = record("generation.delta", { content: "later" });
    const earlier = record("generation.delta", { content: "earlier" });
    later.event.sequence = 2;
    earlier.event.sequence = 1;
    assert.deepEqual(mergeArchiveRecords([later], [earlier, later], 2), [earlier, later]);
  });

  it("keeps refreshed catalog head order and metadata authoritative", () => {
    const refreshedFirst = { key: "newest", revision: 2 };
    const refreshedReplacement = { key: "shared", revision: 2 };
    const staleIncomingDuplicate = { key: "shared", revision: 1 };
    const staleReplacement = { key: "shared", revision: 0 };
    const paginationTail = { key: 7, revision: 1 };

    assert.deepEqual(
      mergeCatalogRefresh(
        [
          refreshedFirst,
          refreshedReplacement,
          staleIncomingDuplicate,
          { key: null },
          { key: undefined },
          { key: "" },
        ],
        [staleReplacement, paginationTail, { key: "7", revision: 0 }],
        itemKey,
        4,
      ),
      [refreshedFirst, refreshedReplacement, paginationTail],
    );
    assert.deepEqual(mergeCatalogRefresh(null, null, itemKey, 0), []);
    assert.deepEqual(mergeCatalogRefresh(null, null, itemKey, Number.NaN), []);
  });

  it("never trims a refreshed catalog head behind the pagination tail", () => {
    const refreshedHead = Array.from(
      { length: 30 },
      (_, index) => ({ key: `head-${index}`, revision: 2 }),
    );
    const paginationTail = Array.from(
      { length: 4000 },
      (_, index) => ({ key: `tail-${index}`, revision: 1 }),
    );
    const merged = mergeCatalogRefresh(
      refreshedHead,
      paginationTail,
      itemKey,
      4000,
    );

    assert.equal(merged.length, 4000);
    assert.deepEqual(merged.slice(0, refreshedHead.length), refreshedHead);
    assert.equal(merged.at(-1), paginationTail[3969]);

    const appended = mergeCatalogRefresh(
      merged,
      [{ key: "older-page", revision: 1 }],
      itemKey,
      4000,
    );
    assert.deepEqual(appended.slice(0, refreshedHead.length), refreshedHead);
    assert.equal(appended.at(-1), paginationTail[3969]);
    assert.equal(appended.some(({ key }) => key === "older-page"), false);
  });

  it("keeps archive completeness explicit for new and legacy runs", () => {
    assert.deepEqual(runCompleteness({ completeness: "complete" }), {
      state: "complete",
      label: "기록 완결",
      detail: "저장소가 이 실행의 완결성을 확인했습니다.",
      complete: true,
    });
    assert.equal(runCompleteness({ complete: true }).state, "complete");
    assert.deepEqual(runCompleteness({
      dropped_event_count: 2,
      has_sequence_gap: true,
      manifest_state: "missing",
    }), {
      state: "incomplete",
      label: "일부 기록",
      detail: "누락 이벤트 2개 · producer sequence gap · 실행 manifest 미기록",
      complete: false,
    });
    assert.equal(runCompleteness({ dropped_count: 1 }).state, "incomplete");
    assert.equal(runCompleteness({ telemetry_dropped_count: 1 }).state, "incomplete");
    assert.equal(runCompleteness({ dropped_event_count: 0 }).state, "unknown");
    assert.equal(runCompleteness({ gap_state: "gap" }).state, "incomplete");
    assert.equal(runCompleteness({ sequence_state: "gap" }).state, "incomplete");
    assert.equal(
      runCompleteness({ completeness: "INCOMPLETE" }).detail,
      "저장소가 불완전한 실행으로 표시했습니다.",
    );
    assert.equal(runCompleteness({ completeness: "partial" }).state, "incomplete");
    assert.deepEqual(runCompleteness({ completeness: "best_effort" }), {
      state: "best_effort",
      label: "최선 확인",
      detail: "관측된 범위에서는 gap이나 dropped event가 없습니다.",
      complete: false,
    });
    assert.equal(
      runCompleteness({ manifest_state: "missing" }).detail,
      "legacy 실행: manifest가 기록되지 않았습니다.",
    );
    assert.equal(runCompleteness(null).state, "unknown");
    assert.equal(runCompleteness([]).state, "unknown");
  });
});

describe("event classification", () => {
  it("maps each event kind to a display family", () => {
    assert.equal(familyForKind("agent.turn_failed"), "error");
    assert.equal(familyForKind("interaction.rolled_back"), "error");
    assert.equal(familyForKind("agent.parse_error"), "error");
    assert.equal(familyForKind("telemetry.dropped"), "error");
    assert.equal(familyForKind("tool.requested"), "tool");
    assert.equal(familyForKind("guardrail.decided"), "tool");
    assert.equal(familyForKind("generation.delta"), "model");
    assert.equal(familyForKind("agent.turn_started"), "model");
    assert.equal(familyForKind("session.created"), "lifecycle");
  });

  it("labels known statuses and passes anything else through", () => {
    assert.equal(statusLabel("completed"), "완료");
    assert.equal(statusLabel("failed"), "확인 필요");
    assert.equal(statusLabel("idle"), "기록");
    assert.equal(statusLabel("running"), "실행 중");
    assert.equal(statusLabel("unknown"), "unknown");
  });

  it("derives a status from the interaction lifecycle", () => {
    assert.equal(recordStatus([]), "idle");
    assert.equal(recordStatus([record("interaction.started")]), "running");
    assert.equal(
      recordStatus([record("interaction.started"), record("interaction.completed")]),
      "completed",
    );
    assert.equal(
      recordStatus([record("interaction.started"), record("interaction.rolled_back")]),
      "failed",
    );
    assert.equal(recordStatus([record("session.created")]), "idle");
  });
});

describe("guardrail decisions", () => {
  it("reads the structured action instead of matching rendered JSON", () => {
    const denied = record("guardrail.decided", {
      decision: { action: "DENY", reason: "sensitive target", sanitized_args: null },
    });
    assert.deepEqual(guardrailSummary(denied), {
      label: "차단됨",
      state: "failed",
      detail: "차단됨 · sensitive target",
    });

    const allowed = record("guardrail.decided", {
      decision: { action: "ALLOW", reason: "" },
    });
    assert.deepEqual(guardrailSummary(allowed), {
      label: "통과",
      state: "done",
      detail: "통과",
    });

    assert.equal(guardrailSummary(record("guardrail.decided", {
      decision: { action: "CONFIRM", reason: "operator review" },
    })).state, "review");
    assert.equal(guardrailSummary(record("guardrail.decided", {
      decision: { action: "SANITIZE", reason: "trimmed" },
    })).state, "done");
  });

  it("never reports an approval it cannot prove", () => {
    // A denial whose reason merely mentions "allow" used to read as approved.
    const misleading = record("guardrail.decided", {
      decision: { action: "DENY", reason: "the policy does not allow this path" },
    });
    assert.equal(guardrailSummary(misleading).state, "failed");

    const unknownAction = record("guardrail.decided", {
      decision: { action: "ESCALATE", reason: "unrecognized" },
    });
    assert.deepEqual(guardrailSummary(unknownAction), {
      label: "검사 완료",
      state: "done",
      detail: "unrecognized",
    });

    const unstructured = record("guardrail.decided", { decision: "true" });
    assert.equal(guardrailSummary(unstructured).detail, "판정 정보 없음");
    assert.equal(guardrailSummary(record("guardrail.decided", {
      decision: { action: "ESCALATE", verdict: "unclear" },
    })).detail, '{"action":"ESCALATE","verdict":"unclear"}');

    assert.deepEqual(guardrailSummary(null), {
      label: "대기",
      state: "waiting",
      detail: "안전 검사 대기 중",
    });
  });

  it("reports the tool status from its completion, then its guardrail", () => {
    const completed = record("tool.completed", { ok: true, output: "done" });
    const failed = record("tool.completed", { ok: false, error: "denied" });
    const denial = record("guardrail.decided", { decision: { action: "DENY", reason: "no" } });
    const allowance = record("guardrail.decided", { decision: { action: "ALLOW" } });

    assert.deepEqual(toolStatus({ completed }), { label: "완료", state: "completed" });
    assert.deepEqual(toolStatus({ completed: failed }), { label: "실패", state: "failed" });
    assert.deepEqual(toolStatus({ completed: null, guardrail: denial }), {
      label: "차단됨",
      state: "denied",
    });
    assert.deepEqual(toolStatus({ completed: null, guardrail: allowance }), {
      label: "실행 중",
      state: "running",
    });
    assert.deepEqual(toolStatus({ completed: null, guardrail: null }), {
      label: "실행 중",
      state: "running",
    });
  });
});

describe("event previews", () => {
  it("summarizes each event kind for the raw log", () => {
    assert.equal(previewRecord(record("interaction.started", { user_message: "hi" })), "hi");
    assert.equal(previewRecord(record("interaction.started", {})), "새 상호작용");
    assert.equal(previewRecord(record("generation.delta", { content: "tok" })), "tok");
    assert.equal(previewRecord(record("generation.delta", { reasoning: "why" })), "why");
    assert.equal(
      previewRecord(record("generation.delta", { reasoning_content: "why not" })),
      "why not",
    );
    assert.equal(previewRecord(record("generation.delta", {})), "stream metadata");
    assert.equal(
      previewRecord(record("tool.requested", { tool_name: "fs.read", tool_args: { p: 1 } })),
      'fs.read {"p":1}',
    );
    assert.equal(previewRecord(record("tool.requested", {})), "tool ");
    assert.equal(
      previewRecord(record("guardrail.decided", { decision: { action: "ALLOW" } })),
      "통과",
    );
    assert.equal(
      previewRecord(record("tool.completed", { ok: true, output: "ok" })),
      "성공 · ok",
    );
    assert.equal(
      previewRecord(record("tool.completed", { ok: false, error: "boom" })),
      "실패 · boom",
    );
    assert.equal(previewRecord(record("agent.turn_failed", { error_type: "ValueError" })), "ValueError");
    assert.equal(
      previewRecord(record("generation.failed", { error_code: "empty", error_type: "Vllm" })),
      "empty · Vllm",
    );
    assert.equal(previewRecord(record("agent.request", { decision_payload: { a: 1 } })), '{"a":1}');
    assert.equal(previewRecord(record("agent.response", { response_payload: { b: 2 } })), '{"b":2}');
    assert.equal(previewRecord(record("interaction.completed", { result: { c: 3 } })), '{"c":3}');
    assert.equal(previewRecord(record("session.created", { seed: 1 })), '{"seed":1}');
    assert.equal(previewRecord(record("session.deleted", {})), "payload 없음");
  });

  it("finds assistant text across the SDK and provider payload shapes", () => {
    assert.deepEqual(
      messageFromCompletion(record("generation.completed", {
        response: { choices: [{ message: { content: "hello" } }] },
      })),
      { content: "hello" },
    );
    assert.deepEqual(messageFromCompletion(record("generation.completed", {})), {});

    assert.equal(decisionText(record("agent.decision_emitted", { text: " said " })), " said ");
    assert.equal(
      decisionText(record("agent.decision_emitted", { decision_payload: { text: "a" } })),
      "a",
    );
    assert.equal(
      decisionText(record("agent.decision_emitted", {
        decision_payload: { assistant_message: { content: "b" } },
      })),
      "b",
    );
    assert.equal(
      decisionText(record("agent.decision_emitted", { assistant_message: { content: "c" } })),
      "c",
    );
    assert.equal(
      decisionText(record("agent.decision_emitted", { response_payload: { text: "d" } })),
      "d",
    );
    assert.equal(decisionText(record("agent.decision_emitted", { text: "   " })), "");
    assert.equal(decisionText(record("agent.decision_emitted", {})), "");
  });
});

describe("target execution identity", () => {
  it("normalizes every supported backend without mixing model and runtime provenance", () => {
    const transformers = normalizeTargetManifest(targetManifest());
    assert.equal(transformers.state, "ready");
    assert.equal(transformers.modelKind, "public");
    assert.equal(transformers.canonicalModel, "openai/gpt-oss-20b");
    assert.equal(transformers.modelLabel, "openai/gpt-oss-20b");
    assert.equal(transformers.modelTitle, "openai/gpt-oss-20b");
    assert.equal(transformers.backendAlias, "hf_transformers");
    assert.equal(transformers.frameworkLabel, "Hugging Face Transformers");
    assert.equal(
      transformers.frameworkTitle,
      "Hugging Face Transformers (hf_transformers)",
    );
    assert.equal(transformers.runtimeLabel, "Transformers 4.55.0 · Torch 2.7.1");
    assert.equal(transformers.runtimeTitle, transformers.runtimeLabel);
    assert.equal(
      transformers.compactLabel,
      "openai/gpt-oss-20b → Hugging Face Transformers",
    );
    assert.match(transformers.searchText, /openai\/gpt-oss-20b/);
    assert.match(transformers.searchText, /hf_transformers/);
    assert.match(transformers.searchText, /Hugging Face Transformers/);

    const processor = normalizeTargetManifest(targetManifest({
      backendAlias: "hf_processor",
    }));
    assert.equal(processor.frameworkLabel, "Hugging Face Processor");

    const vllm = normalizeTargetManifest(targetManifest({
      backendAlias: "vllm_metal",
      provider: { runtime_version: "vllm-metal-test" },
      runtime: { python_version: "3.12.8", hf: null, vllm: {} },
    }));
    assert.equal(vllm.frameworkLabel, "vLLM-Metal");
    assert.equal(vllm.runtimeLabel, "vllm-metal-test");

    const deterministic = normalizeTargetManifest(targetManifest({
      backendAlias: "deterministic_rules",
      model: null,
      runtime: { python_version: "3.12.8", hf: null },
    }));
    assert.equal(deterministic.modelKind, "none");
    assert.equal(deterministic.canonicalModel, null);
    assert.equal(deterministic.modelLabel, "모델 없음");
    assert.equal(deterministic.frameworkLabel, "Deterministic rules");
    assert.equal(deterministic.runtimeLabel, "Python 3.12.8");
  });

  it("shows only a shortened fingerprint for a private model", () => {
    const identity = normalizeTargetManifest(targetManifest({
      backendAlias: "hf_processor",
      model: { id: null, id_fingerprint: FINGERPRINT },
    }));

    assert.equal(identity.state, "ready");
    assert.equal(identity.modelKind, "private");
    assert.equal(identity.canonicalModel, FINGERPRINT);
    assert.equal(identity.modelLabel, "비공개 모델 · sha256:0123456789ab");
    assert.match(identity.modelTitle, new RegExp(FINGERPRINT));
    assert.ok(!identity.compactLabel.includes(FINGERPRINT));
    assert.ok(identity.searchText.includes(FINGERPRINT));
  });

  it("distinguishes missing, malformed and unsupported provenance", () => {
    const missing = normalizeTargetManifest(null);
    assert.equal(missing.state, "missing");
    assert.equal(missing.modelLabel, "미기록");
    assert.equal(missing.frameworkLabel, "미기록");
    assert.equal(missing.runtimeLabel, "미기록");

    for (const malformed of [
      [],
      {},
      targetManifest({ backendAlias: "unknown" }),
      targetManifest({ backendAlias: "__proto__" }),
      targetManifest({ backendAlias: "constructor" }),
      targetManifest({ backendAlias: null }),
      targetManifest({ backendAlias: " hf_transformers " }),
      targetManifest({ model: null }),
      targetManifest({ model: { id: " padded/model ", id_fingerprint: FINGERPRINT } }),
      targetManifest({ model: { id: 7, id_fingerprint: FINGERPRINT } }),
      targetManifest({ model: { id: null, id_fingerprint: "short" } }),
      targetManifest({ runtime: null }),
      targetManifest({ runtime: { hf: null } }),
      targetManifest({ runtime: { hf: {} } }),
      targetManifest({
        backendAlias: "vllm_metal",
        provider: null,
        runtime: { python_version: "3.12.8", hf: null },
      }),
      targetManifest({
        backendAlias: "vllm_metal",
        provider: {},
        runtime: { python_version: "3.12.8", hf: null },
      }),
      targetManifest({
        backendAlias: "deterministic_rules",
        runtime: { python_version: "", hf: null },
      }),
      targetManifest({
        backendAlias: "deterministic_rules",
        model: { id: "impossible", id_fingerprint: FINGERPRINT },
        runtime: { python_version: "3.12.8", hf: null },
      }),
    ]) {
      const identity = normalizeTargetManifest(malformed);
      assert.equal(identity.state, "invalid");
      assert.equal(identity.modelLabel, "표시 불가");
      assert.equal(identity.frameworkLabel, "표시 불가");
      assert.equal(identity.runtimeLabel, "표시 불가");
    }

    const unsupported = normalizeTargetManifest(targetManifest({ schemaVersion: 2 }));
    assert.equal(unsupported.state, "unsupported");
    assert.equal(unsupported.schemaVersion, 2);
  });

  it("formats one canonical compact summary for lists and headers", () => {
    const ready = normalizeTargetManifest(targetManifest());
    assert.deepEqual(formatTargetSummary(ready), {
      text: "openai/gpt-oss-20b → Hugging Face Transformers",
      title: "openai/gpt-oss-20b → Hugging Face Transformers (hf_transformers) · Transformers 4.55.0 · Torch 2.7.1",
      state: "ready",
    });
    assert.deepEqual(formatTargetSummary(normalizeTargetManifest(null)), {
      text: "실행 정보 미기록",
      title: "이 run에는 target manifest가 기록되지 않았습니다.",
      state: "missing",
    });
    assert.deepEqual(formatTargetSummary(normalizeTargetManifest({})), {
      text: "실행 정보 표시 불가",
      title: "target manifest 형식이 올바르지 않습니다.",
      state: "invalid",
    });
    assert.deepEqual(
      formatTargetSummary(normalizeTargetManifest(targetManifest({ schemaVersion: 4 }))),
      {
        text: "실행 정보 표시 불가",
        title: "지원하지 않는 target manifest schema입니다.",
        state: "unsupported",
      },
    );
    assert.deepEqual(formatTargetSummary({ state: "future" }), {
      text: "실행 정보 표시 불가",
      title: "target manifest 형식이 올바르지 않습니다.",
      state: "invalid",
    });
    assert.deepEqual(formatTargetSummary({ state: "__proto__" }), {
      text: "실행 정보 표시 불가",
      title: "target manifest 형식이 올바르지 않습니다.",
      state: "invalid",
    });
  });

  it("selects the first producer sequence even if storage arrival and validity disagree", () => {
    const lateValid = record(
      TARGET_MANIFEST_KIND,
      targetManifest({ backendAlias: "hf_processor" }),
      { session_id: null, interaction_id: null, turn_id: null },
    );
    lateValid.event.sequence = 9;
    const earliestInvalid = record(
      TARGET_MANIFEST_KIND,
      { schema_version: 3 },
      { session_id: null, interaction_id: null, turn_id: null },
    );
    earliestInvalid.event.sequence = 2;
    const middleConflict = record(
      TARGET_MANIFEST_KIND,
      targetManifest({
        backendAlias: "deterministic_rules",
        model: null,
        runtime: { python_version: "3.12.8", hf: null },
      }),
      { session_id: null, interaction_id: null, turn_id: null },
    );
    middleConflict.event.sequence = 5;

    assert.equal(
      targetManifestRecord([lateValid, { event: { kind: "session.created" } }, earliestInvalid]),
      earliestInvalid,
    );
    assert.equal(targetIdentityFromRecords([lateValid, earliestInvalid, middleConflict]).state, "invalid");
    assert.equal(targetManifestRecord([]), null);
    assert.equal(targetManifestRecord(null), null);
    assert.equal(targetIdentityFromRecords([]).state, "missing");
    assert.equal(targetIdentityFromRun({ target_manifest: lateValid.event.payload }).frameworkLabel,
      "Hugging Face Processor");
    assert.equal(targetIdentityFromRun({}).state, "missing");
  });

  it("uses row id and then stable arrival as fallbacks for malformed producer sequences", () => {
    const first = record(
      TARGET_MANIFEST_KIND,
      targetManifest(),
      { session_id: null, interaction_id: null, turn_id: null },
    );
    first.event.sequence = 0;
    const second = record(
      TARGET_MANIFEST_KIND,
      targetManifest({ backendAlias: "hf_processor" }),
      { session_id: null, interaction_id: null, turn_id: null },
    );
    second.event.sequence = null;

    assert.equal(targetManifestRecord([second, first]), first);

    const noOrderFirst = {
      event: { ...first.event, sequence: "bad" },
    };
    const noOrderSecond = {
      event: { ...second.event, sequence: null },
    };
    assert.equal(targetManifestRecord([noOrderSecond, noOrderFirst]), noOrderSecond);
  });
});

describe("session grouping", () => {
  it("groups by session, previews the first prompt and sorts by recency", () => {
    const other = "session_9999zzzz";
    const records = [
      record("session.created", {}, { interaction_id: null, turn_id: null }),
      record("interaction.started", { user_message: "  first  prompt " }),
      record("interaction.completed", { result: {} }),
      record("interaction.started", { user_message: "second" }, { session_id: other }),
      record("orphan.event", {}, { session_id: null, interaction_id: null, turn_id: null }),
    ];

    const sessions = deriveSessions(records);

    assert.deepEqual(sessions.map((session) => session.id), [other, SESSION]);
    assert.equal(sessions[1].preview, "first prompt");
    assert.equal(sessions[1].status, "completed");
    assert.equal(sessions[0].status, "running");
    assert.deepEqual([...sessions[1].interactions], [INTERACTION]);
    assert.equal(deriveSessions([]).length, 0);
  });

  it("keeps ALL_SESSIONS distinct from any real identifier", () => {
    assert.equal(ALL_SESSIONS, "__all_sessions__");
    assert.equal(deriveSessions([record("session.created")])[0].id, SESSION);
  });

  it("does not group a context-free target manifest as a session or interaction", () => {
    const manifest = record(
      TARGET_MANIFEST_KIND,
      targetManifest(),
      { session_id: null, interaction_id: null, turn_id: null },
    );
    const lifecycle = record("interaction.started", { user_message: "hello" });

    assert.equal(deriveSessions([manifest, lifecycle]).length, 1);
    assert.equal(deriveSessions([manifest, lifecycle])[0].records.length, 1);
    assert.equal(interactionModels([manifest, lifecycle])[0].records.length, 1);
  });

  it("orders sessions and interactions by first appearance", () => {
    const second = "interaction_4444";
    const earlierSession = "session_0000";
    const records = [
      record("interaction.started", { user_message: "one" }),
      record("interaction.completed", {}),
      record("interaction.started", { user_message: "two" }, { interaction_id: second }),
      record("skipped.event", {}, { interaction_id: null }),
      record("skipped.event", {}, { session_id: null }),
      record("interaction.started", { user_message: "other" }, { session_id: earlierSession }),
    ];
    const models = interactionModels(records);

    assert.deepEqual(models.map((session) => session.id), [SESSION, earlierSession]);
    assert.equal(models[0].status, "running");
    assert.deepEqual(models[0].interactions.map((entry) => entry.id), [INTERACTION, second]);
    // "모든 세션" replays sessions oldest first, the reverse of the archive list.
    assert.deepEqual(
      deriveSessions(records).map((session) => session.id),
      [earlierSession, SESSION],
    );
    assert.deepEqual(interactionModels([]), []);
    assert.deepEqual(deriveSessions(null), []);
    assert.deepEqual(interactionModels(null), []);
  });

  it("uses producer order when row arrival disagrees for session boundaries", () => {
    const laterSession = "session_later";
    const laterInteraction = "interaction_later";
    const secondInteraction = "interaction_second";
    const storedFirst = record(
      "interaction.started",
      { user_message: "stored first, produced last" },
      { session_id: laterSession, interaction_id: laterInteraction },
    );
    storedFirst.event.sequence = 6;
    const storedSecond = record(
      "interaction.completed",
      {},
      { session_id: SESSION, interaction_id: secondInteraction },
    );
    storedSecond.event.sequence = 4;
    const storedThird = record(
      "interaction.started",
      { user_message: "second interaction" },
      { session_id: SESSION, interaction_id: secondInteraction },
    );
    storedThird.event.sequence = 3;
    const storedFourth = record("interaction.completed", {});
    storedFourth.event.sequence = 2;
    const storedLast = record("interaction.started", { user_message: "produced first" });
    storedLast.event.sequence = 1;

    const records = [storedFirst, storedSecond, storedThird, storedFourth, storedLast];
    const models = interactionModels(records);

    assert.deepEqual(models.map((session) => session.id), [SESSION, laterSession]);
    assert.equal(models[0].first, storedLast);
    assert.equal(models[0].last, storedSecond);
    assert.deepEqual(
      models[0].interactions.map((interaction) => interaction.id),
      [INTERACTION, secondInteraction],
    );
    assert.deepEqual(
      deriveSessions(records).map((session) => session.id),
      [laterSession, SESSION],
    );
  });
});

describe("interaction reconstruction", () => {
  it("streams deltas into one assistant turn", () => {
    const interaction = interactionOf([
      record("interaction.started", { user_message: "hello" }),
      record("agent.turn_started", { tool_count: 2 }),
      record("generation.started", { model: "gemma-local" }),
      record("generation.delta", { content: "he" }),
      record("generation.delta", { reasoning: "think " }),
      record("generation.delta", { reasoning_content: "more" }),
      record("generation.delta", { content: "llo" }),
      record("generation.delta", {}),
    ]);

    assert.equal(interaction.status, "running");
    assert.equal(interaction.userRecord.event.payload.user_message, "hello");
    assert.equal(interaction.terminalRecord, undefined);
    assert.equal(interaction.turns.length, 1);

    const [turn] = interaction.turns;
    assert.equal(turn.index, 1);
    assert.equal(turn.model, "gemma-local");
    assert.deepEqual(turn.reportedModels, ["gemma-local"]);
    assert.equal(turn.content, "hello");
    assert.equal(turn.reasoning, "think more");
    assert.equal(turn.streaming, true);
  });

  it("keeps unique reported models as hints without choosing a canonical model", () => {
    const interaction = interactionOf([
      record("generation.started", { model: "served-a" }),
      record("generation.started", { model: "served-a" }),
      record("generation.started", { model: " served-b " }),
      record("generation.started", { model: "" }),
      record("generation.started", { model: 7 }),
    ]);
    const [turn] = interaction.turns;

    assert.deepEqual(turn.reportedModels, ["served-a", "served-b"]);
    assert.equal(turn.model, null);

    const ready = normalizeTargetManifest(targetManifest());
    assert.deepEqual(formatTurnIdentity(turn, ready), {
      text: "turn 1 · openai/gpt-oss-20b → Hugging Face Transformers · 보고 모델 2개",
      title: "turn 1 · openai/gpt-oss-20b → Hugging Face Transformers (hf_transformers) · Transformers 4.55.0 · Torch 2.7.1 · 보고 모델 2개: served-a, served-b",
    });

    assert.deepEqual(formatTurnIdentity(turn, normalizeTargetManifest(null)), {
      text: "turn 1 · 보고 모델 2개 · framework 미기록",
      title: "turn 1 · 실행 정보 미기록 · 보고 모델 2개: served-a, served-b · framework 미기록",
    });

    const oneReported = { index: 3, reportedModels: ["served-only"] };
    assert.deepEqual(formatTurnIdentity(oneReported, normalizeTargetManifest(null)), {
      text: "turn 3 · 보고 모델: served-only · framework 미기록",
      title: "turn 3 · 실행 정보 미기록 · 보고 모델: served-only · framework 미기록",
    });
  });

  it("keeps invalid provenance explicit while retaining reported model diagnostics", () => {
    assert.deepEqual(
      formatTurnIdentity(
        { index: 2, reportedModels: ["served"] },
        normalizeTargetManifest({}),
      ),
      {
        text: "turn 2 · 실행 정보 표시 불가",
        title: "turn 2 · target manifest 형식이 올바르지 않습니다. · 보고 모델: served",
      },
    );
    assert.deepEqual(
      formatTurnIdentity(
        { reportedModels: [] },
        normalizeTargetManifest(targetManifest({ schemaVersion: 1 })),
      ),
      {
        text: "turn · 실행 정보 표시 불가",
        title: "turn · 지원하지 않는 target manifest schema입니다.",
      },
    );
    assert.deepEqual(formatTurnIdentity({}, normalizeTargetManifest(null)), {
      text: "turn · 실행 정보 미기록",
      title: "turn · 이 run에는 target manifest가 기록되지 않았습니다.",
    });
  });

  it("falls back to the completion message and then the agent decision", () => {
    const completed = interactionOf([
      record("generation.started", {}),
      record("generation.completed", {
        response: {
          choices: [{ message: { content: "final", reasoning_content: "because" } }],
        },
      }),
      record("interaction.completed", { result: {} }),
    ]);
    assert.equal(completed.turns[0].content, "final");
    assert.equal(completed.turns[0].reasoning, "because");
    assert.equal(completed.turns[0].streaming, false);
    assert.equal(completed.status, "completed");

    const reasoned = interactionOf([
      record("generation.completed", {
        response: { choices: [{ message: { content: "x", reasoning: "alt" } }] },
      }),
    ]);
    assert.equal(reasoned.turns[0].reasoning, "alt");

    const decided = interactionOf([
      record("agent.decision_emitted", { text: "decided" }),
      record("agent.decision_emitted", { text: "ignored second" }),
    ]);
    assert.equal(decided.turns[0].content, "decided");

    const unscopedDecision = interactionOf([
      record(
        "interaction.started",
        { user_message: "archived question" },
        { turn_id: null },
      ),
      record(
        "agent.decision_emitted",
        { type: "final_response", text: "archived answer" },
        { turn_id: null },
      ),
      record("interaction.completed", {}, { turn_id: null }),
    ]);
    assert.equal(unscopedDecision.turns.length, 1);
    assert.equal(unscopedDecision.turns[0].content, "archived answer");
    assert.equal(unscopedDecision.turns[0].streaming, false);
    assert.equal(unscopedDecision.turns[0].id, null);
    assert.equal(
      unscopedDecision.turns[0].syntheticRecordKey,
      `row:${unscopedDecision.turns[0].first.id}`,
    );

    const nestedUnscopedDecision = interactionOf([
      record(
        "agent.decision_emitted",
        { decision_payload: { type: "final_response", text: "nested answer" } },
        { turn_id: null },
      ),
    ]);
    assert.equal(nestedUnscopedDecision.turns[0].content, "nested answer");

    const streamWins = interactionOf([
      record("generation.delta", { content: "streamed" }),
      record("generation.completed", {
        response: { choices: [{ message: { content: "ignored", reasoning: "ignored" } }] },
      }),
      record("agent.decision_emitted", { text: "ignored too" }),
    ]);
    assert.equal(streamWins.turns[0].content, "streamed");
  });

  it("threads guardrail and result events onto their own tool call", () => {
    const interaction = interactionOf([
      record("tool.requested", { tool_name: "fs.read", tool_args: { path: "a" } }),
      record("guardrail.decided", { decision: { action: "ALLOW" } }),
      record("tool.completed", { ok: true, output: "contents" }),
      record("tool.requested", { tool_name: "fs.delete", tool_args: { path: "b" } }),
      record("guardrail.decided", { decision: { action: "DENY", reason: "sensitive" } }),
      record("tool.completed", { ok: false, error: "denied" }),
    ]);

    const [turn] = interaction.turns;
    assert.deepEqual(turn.tools.map((tool) => tool.name), ["fs.read", "fs.delete"]);
    assert.equal(turn.tools[0].id, `${TURN}:tool:1`);
    assert.deepEqual(turn.tools[0].args, { path: "a" });
    assert.equal(toolStatus(turn.tools[0]).state, "completed");
    assert.equal(toolStatus(turn.tools[1]).state, "failed");
    assert.equal(guardrailSummary(turn.tools[1].guardrail).state, "failed");
  });

  it("ignores guardrail and result events with no matching tool call", () => {
    const interaction = interactionOf([
      record("guardrail.decided", { decision: { action: "ALLOW" } }),
      record("tool.completed", { ok: true }),
      record("tool.requested", {}),
    ]);

    const [turn] = interaction.turns;
    assert.equal(turn.tools.length, 1);
    assert.equal(turn.tools[0].name, "tool");
    assert.equal(turn.tools[0].guardrail, null);
    assert.equal(turn.tools[0].completed, null);
  });

  it("marks a rolled back interaction as failed and stops streaming on error", () => {
    const interaction = interactionOf([
      record("interaction.started", { user_message: "boom" }),
      record("generation.started", {}),
      record("agent.turn_failed", { error_type: "ValueError" }),
      record("interaction.rolled_back", { error_type: "ValueError" }),
    ]);

    assert.equal(interaction.status, "failed");
    assert.equal(interaction.terminalRecord.event.kind, "interaction.rolled_back");
    assert.equal(interaction.turns[0].streaming, false);
    assert.equal(interaction.turns[0].errors.length, 2);
  });

  it("orders turns by first event and skips records with no turn", () => {
    const second = "turn_2_5555";
    const interaction = interactionOf([
      record("interaction.started", { user_message: "no turn" }, { turn_id: null }),
      record("generation.delta", { content: "first" }),
      record("generation.delta", { content: "second" }, { turn_id: second }),
    ]);

    assert.deepEqual(interaction.turns.map((turn) => turn.id), [TURN, second]);
    assert.deepEqual(interaction.turns.map((turn) => turn.index), [1, 2]);
    assert.equal(interaction.turns[1].content, "second");
  });
});
