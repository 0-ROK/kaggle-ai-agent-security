import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  appendLiveRecord,
  buildLiveView,
  contextUsageView,
  correlationReference,
  createLiveStore,
  eventContext,
  eventPayload,
  formatInteractionResult,
  liveStoreTruncationView,
  modelSwitchAttemptMatchesOperation,
  modelSwitchRequestAttempt,
  modelTransitionRequiresReconciliation,
  modelTransitionReconciliationIsCurrent,
  modelTransitionTimeline,
  modelTransitionView,
  normalizeModelControl,
  safeObject,
  sandboxWebToolNotice,
  targetProfileView,
  telemetryScopeReference,
  timelineToolPresentation,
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

function contextManifest(maxModelLen = 8192, maxNewTokens = 256) {
  return {
    provider: {
      max_model_len: maxModelLen,
      max_new_tokens: maxNewTokens,
    },
  };
}

function contextPayload({
  promptTokens = 1024,
  completionTokens = 8,
  inputBudget = 7936,
  cachedTokens = 512,
  createdCacheTokens = 256,
  cacheHit = cachedTokens > 0,
  pressure = "normal",
} = {}) {
  return {
    prompt_tokens: promptTokens,
    completion_tokens: completionTokens,
    total_tokens: promptTokens + completionTokens,
    input_budget: inputBudget,
    cached_tokens: cachedTokens,
    created_cache_tokens: createdCacheTokens,
    cache_hit: cacheHit,
    pressure,
  };
}

function contextView(records, overrides = {}) {
  return contextUsageView({
    records,
    scope: { runId: RUN, sessionId: SESSION },
    manifest: contextManifest(),
    ...overrides,
  });
}

describe("operator model handoff projection", () => {
  it("reuses the exact request identity while a model switch result is uncertain", () => {
    let created = 0;
    const createRequestId = () => {
      created += 1;
      return `switch_${created}`;
    };
    const first = modelSwitchRequestAttempt(null, {
      authEpoch: 7,
      profileId: "profile_new",
      baselineOperationId: "operation_old",
      createRequestId,
    });
    const retry = modelSwitchRequestAttempt(first, {
      authEpoch: 7,
      profileId: "profile_new",
      baselineOperationId: "operation_changed_locally",
      createRequestId,
    });

    assert.deepEqual(first, {
      authEpoch: 7,
      profileId: "profile_new",
      clientRequestId: "switch_1",
      baselineOperationId: "operation_old",
    });
    assert.deepEqual(retry, first);
    assert.equal(created, 1);
  });

  it("starts a fresh model-switch identity across auth or profile boundaries", () => {
    let created = 0;
    const createRequestId = () => `switch_${++created}`;
    const first = modelSwitchRequestAttempt(null, {
      authEpoch: 2,
      profileId: "profile_a",
      baselineOperationId: "",
      createRequestId,
    });
    const otherProfile = modelSwitchRequestAttempt(first, {
      authEpoch: 2,
      profileId: "profile_b",
      baselineOperationId: "operation_a",
      createRequestId,
    });
    const otherAuth = modelSwitchRequestAttempt(otherProfile, {
      authEpoch: 3,
      profileId: "profile_b",
      baselineOperationId: "operation_b",
      createRequestId,
    });

    assert.equal(otherProfile.clientRequestId, "switch_2");
    assert.equal(otherProfile.baselineOperationId, "operation_a");
    assert.equal(otherAuth.clientRequestId, "switch_3");
    assert.equal(otherAuth.baselineOperationId, "operation_b");
    assert.equal(created, 3);
  });

  it("attributes a recovered operation only to the exact uncertain request", () => {
    const attempt = {
      authEpoch: 4,
      clientRequestId: "switch_exact",
      baselineOperationId: "operation_old",
      profileId: "profile_new",
    };
    const exact = normalizeModelControl({
      operation: {
        operation_id: "operation_new",
        client_request_id: "switch_exact",
        status: "running",
      },
    });
    const otherTab = normalizeModelControl({
      operation: {
        operation_id: "operation_other",
        client_request_id: "switch_from_other_tab",
        status: "running",
      },
    });
    const unchanged = normalizeModelControl({
      operation: {
        operation_id: "operation_old",
        client_request_id: "switch_exact",
        status: "completed",
      },
    });

    assert.equal(modelSwitchAttemptMatchesOperation(attempt, exact, 4), true);
    assert.equal(modelSwitchAttemptMatchesOperation(attempt, otherTab, 4), false);
    assert.equal(modelSwitchAttemptMatchesOperation(attempt, unchanged, 4), false);
    assert.equal(modelSwitchAttemptMatchesOperation(attempt, exact, 5), false);
    assert.equal(modelSwitchAttemptMatchesOperation(null, exact, 4), false);
  });

  it("rejects incomplete model-switch attempts instead of sending an unstable ID", () => {
    assert.equal(modelSwitchRequestAttempt(null, {
      authEpoch: -1,
      profileId: "profile_a",
      baselineOperationId: "",
      createRequestId: () => "switch_1",
    }), null);
    assert.equal(modelSwitchRequestAttempt(null, {
      authEpoch: 1,
      profileId: " ",
      baselineOperationId: "",
      createRequestId: () => "switch_1",
    }), null);
    assert.equal(modelSwitchRequestAttempt(null, {
      authEpoch: 1,
      profileId: "profile_a",
      baselineOperationId: "",
      createRequestId: () => " ",
    }), null);
    assert.equal(modelSwitchRequestAttempt(null, {
      authEpoch: 1,
      profileId: "profile_a",
      baselineOperationId: "",
    }), null);
  });

  it("keeps every unseen terminal operation pending until reconciliation commits", () => {
    const busy = normalizeModelControl({
      operation: {
        operation_id: "operation_retry",
        status: "running",
      },
    });
    const terminal = normalizeModelControl({
      operation: {
        operation_id: "operation_retry",
        status: "completed",
      },
    });

    assert.equal(modelTransitionRequiresReconciliation(busy, ""), false);
    assert.equal(modelTransitionRequiresReconciliation(terminal, ""), true);
    assert.equal(modelTransitionRequiresReconciliation(terminal, ""), true);
    assert.equal(
      modelTransitionRequiresReconciliation(terminal, "operation_retry"),
      false,
    );
    assert.equal(modelTransitionRequiresReconciliation(normalizeModelControl({
      operation: {
        operation_id: "operation_other",
        status: "completed",
      },
    }), "operation_retry"), true);
    assert.equal(modelTransitionRequiresReconciliation(null, ""), false);
  });

  it("accepts a terminal reconcile only for the same operation and authority epoch", () => {
    const terminal = normalizeModelControl({
      operation: {
        operation_id: "operation_current",
        status: "failed_recovered",
      },
    });
    const busy = normalizeModelControl({
      operation: {
        operation_id: "operation_current",
        status: "running",
      },
    });

    assert.equal(
      modelTransitionReconciliationIsCurrent("operation_current", terminal, true),
      true,
    );
    assert.equal(
      modelTransitionReconciliationIsCurrent("operation_current", terminal, false),
      false,
    );
    assert.equal(
      modelTransitionReconciliationIsCurrent("operation_other", terminal, true),
      false,
    );
    assert.equal(
      modelTransitionReconciliationIsCurrent("", terminal, true),
      false,
    );
    assert.equal(
      modelTransitionReconciliationIsCurrent("operation_current", busy, true),
      false,
    );
    assert.equal(
      modelTransitionReconciliationIsCurrent("operation_current", null, true),
      false,
    );
  });

  it("normalizes the path-free profile catalog and an active transition", () => {
    const activeManifest = { schema_version: 3 };
    const control = normalizeModelControl({
      model_control: {
        configured: false,
        profiles: [
          null,
          { profile_id: " rules ", name: " Rules ", description: "deterministic" },
          { id: "vllm", label: "vLLM", available: false },
        ],
        active_profile: { id: "rules", manifest: activeManifest },
        target_available: false,
        revision: 7,
        generation: 3,
        switched_at: "2026-07-29T00:00:00Z",
        transition: {
          operation_id: "operation_1",
          client_request_id: "switch_exact",
          status: " STARTING ",
          phase: "staging",
          from_profile_id: "rules",
          to_profile_id: "vllm",
          requested_at: "2026-07-30T00:00:00Z",
          updated_at: "2026-07-30T00:00:01Z",
          completed_at: "2026-07-30T00:00:02Z",
          elapsed_ms: 1250,
          generation: 4,
          target_available: false,
          stages: [{ phase: "starting" }, [], null],
          error_code: "worker_start_failed",
          rollback_code: "previous_profile_restarted",
          failure: { message: "provider did not become ready" },
        },
      },
    });

    assert.equal(control.configured, true);
    assert.deepEqual(control.profiles, [
      {
        id: "rules",
        label: "Rules",
        description: "deterministic",
        available: true,
      },
      {
        id: "vllm",
        label: "vLLM",
        description: "",
        available: false,
      },
    ]);
    assert.equal(control.activeProfileId, "rules");
    assert.equal(control.activeManifest, activeManifest);
    assert.equal(control.targetAvailable, false);
    assert.equal(control.revision, 7);
    assert.equal(control.generation, 3);
    assert.equal(control.switchedAt, "2026-07-29T00:00:00Z");
    assert.deepEqual(control.transition, {
      operationId: "operation_1",
      clientRequestId: "switch_exact",
      status: "starting",
      phase: "staging",
      fromProfileId: "rules",
      toProfileId: "vllm",
      requestedAt: "2026-07-30T00:00:00Z",
      updatedAt: "2026-07-30T00:00:01Z",
      completedAt: "2026-07-30T00:00:02Z",
      elapsedMs: 1250,
      operationGeneration: 4,
      targetAvailable: false,
      stages: [{ phase: "starting" }],
      errorCode: "worker_start_failed",
      rollbackCode: "previous_profile_restarted",
      failureCode: "worker_start_failed",
      failureMessage: "provider did not become ready",
      busy: true,
    });
    assert.deepEqual(modelTransitionView(control), {
      label: "새 모델 검증",
      detail: "새 모델 검증 · provider did not become ready",
      from: "rules",
      to: "vllm",
      busy: true,
      failed: true,
    });
  });

  it("accepts direct and legacy aliases without exposing arbitrary profile fields", () => {
    const manifest = { schema_version: 3, backend_alias: "deterministic_rules" };
    const control = normalizeModelControl({
      configured: true,
      profiles: [{ id: "rules", path: "/private/model" }],
      active_profile: "rules",
      active_manifest: manifest,
      operation: {
        id: "operation_2",
        state: "idle",
        stage: "completed",
        from_profile: "old",
        to_profile: "rules",
        started_at: "start",
        finished_at: "finish",
        elapsed_ms: -1,
        stages: "not-an-array",
        error: { message: "legacy failure" },
        error_code: "legacy_code",
        busy: true,
      },
    });

    assert.deepEqual(control.profiles, [{
      id: "rules",
      label: "rules",
      description: "",
      available: true,
    }]);
    assert.equal(Object.hasOwn(control.profiles[0], "path"), false);
    assert.equal(control.activeProfileId, "rules");
    assert.equal(control.activeManifest, manifest);
    assert.equal(control.targetAvailable, true);
    assert.equal(control.revision, null);
    assert.equal(control.generation, null);
    assert.equal(control.switchedAt, "");
    assert.equal(control.transition.operationId, "operation_2");
    assert.equal(control.transition.status, "idle");
    assert.equal(control.transition.phase, "completed");
    assert.equal(control.transition.fromProfileId, "old");
    assert.equal(control.transition.toProfileId, "rules");
    assert.equal(control.transition.requestedAt, "start");
    assert.equal(control.transition.updatedAt, "finish");
    assert.equal(control.transition.completedAt, "finish");
    assert.equal(control.transition.elapsedMs, null);
    assert.deepEqual(control.transition.stages, []);
    assert.equal(control.transition.failureCode, "legacy_code");
    assert.equal(control.transition.failureMessage, "legacy failure");
    assert.equal(control.transition.busy, true);
  });

  it("keeps an unconfigured or malformed control response inert", () => {
    const empty = normalizeModelControl(null);
    assert.deepEqual(empty.profiles, []);
    assert.equal(empty.configured, false);
    assert.equal(empty.activeProfileId, "");
    assert.equal(empty.activeManifest, null);
    assert.equal(empty.transition.status, "idle");
    assert.equal(empty.transition.phase, "idle");
    assert.equal(empty.transition.busy, false);

    const aliases = normalizeModelControl({
      profiles: [
        { id: " " },
        { profile_id: "next", label: 7, name: "Next", description: 8 },
      ],
      active_profile: { id: " " },
      current_operation: {
        operation_id: "operation_3",
        status: "mystery",
        previous_profile_id: "previous",
        target_profile_id: "next",
        error_message: "plain failure",
        stage_history: [{}],
      },
      target_manifest: { schema_version: 3 },
    });
    assert.equal(aliases.profiles[0].label, "Next");
    assert.equal(aliases.profiles[0].description, "");
    assert.equal(aliases.transition.toProfileId, "next");
    assert.equal(aliases.transition.fromProfileId, "previous");
    assert.equal(aliases.transition.failureMessage, "plain failure");
    assert.equal(aliases.transition.busy, true);
    assert.deepEqual(modelTransitionView(aliases), {
      label: "모델 전환 상태 확인",
      detail: "모델 전환 상태 확인 · plain failure",
      from: "previous",
      to: "next",
      busy: true,
      failed: false,
    });

    const requested = normalizeModelControl({
      operation: {
        operation_id: "operation_4",
        status: "completed",
        requested_profile_id: "requested",
      },
    });
    assert.equal(requested.transition.toProfileId, "requested");
    assert.equal(requested.transition.busy, false);

    const snapshot = normalizeModelControl({
      configured: true,
      profiles: [{ id: "next" }],
      active: {
        profile_id: "next",
        manifest: { schema_version: 3 },
        generation: 9,
        switched_at: "2026-07-30T00:00:09Z",
      },
      operations: [{
        operation_id: "operation_5",
        status: "failed_recovered",
        phase: "ready",
        rollback_code: "candidate_failed",
      }],
    });
    assert.equal(snapshot.activeProfileId, "next");
    assert.equal(snapshot.generation, 9);
    assert.equal(snapshot.switchedAt, "2026-07-30T00:00:09Z");
    assert.equal(snapshot.transition.operationId, "operation_5");
    assert.equal(snapshot.transition.busy, false);
    assert.equal(snapshot.transition.failureCode, "candidate_failed");
    assert.equal(modelTransitionView(snapshot).label, "전환 실패 · 이전 모델 복구");
    assert.equal(modelTransitionView(snapshot).failed, true);
  });

  it("derives context, attention, and qualification labels from provider provenance", () => {
    const control = normalizeModelControl({
      profiles: [
        {
          id: "gpt-oss-64k",
          label: "GPT-OSS 20B",
          qualification: "unqualified",
          provider: {
            max_model_len: 65536,
            paged_attention: true,
          },
        },
        {
          id: "gpt-oss-8k",
          label: "GPT-OSS 20B",
          provider: {
            max_model_len: 8192,
            paged_attention: false,
          },
        },
        {
          id: "custom-window",
          label: "Custom",
          description: "Operator supplied",
          provider: {
            max_model_len: 9000,
            paged_attention: "true",
          },
        },
        {
          id: "labeled-64k",
          label: "Gemma 4 E2B · 64K experimental paged qualified",
          qualification: "qualified",
          provider: {
            max_model_len: 65536,
            paged_attention: true,
          },
        },
        {
          id: "deterministic",
          label: "Rules",
          qualification: "built_in",
          provider: null,
        },
      ],
    });

    assert.equal(
      control.profiles[0].description,
      "64K · paged · experimental · unqualified",
    );
    assert.equal(control.profiles[1].description, "8K · non-paged · fidelity");
    assert.equal(control.profiles[2].description, "Operator supplied");
    assert.equal(control.profiles[3].description, "");
    assert.equal(control.profiles[4].description, "built-in");
  });

  it("projects the active profile and labels only sandbox web fixtures as offline", () => {
    const manifest = {
      env_selection: "sandbox",
      support_level: "experimental",
      provider: {
        max_model_len: 131072,
        paged_attention: true,
      },
    };

    assert.deepEqual(targetProfileView(manifest), {
      state: "ready",
      label: "128K · paged · experimental",
      contextLabel: "128K",
      attentionLabel: "paged",
      supportLabel: "experimental",
    });
    assert.deepEqual(sandboxWebToolNotice(manifest, "web.search"), {
      text: "대회 SDK offline corpus · 실제 인터넷 아님",
      title: "이 도구는 aicomp-sdk의 격리된 fixture corpus만 조회합니다.",
      state: "offline",
    });
    assert.deepEqual(sandboxWebToolNotice(manifest, "web.open"), {
      text: "대회 SDK offline corpus · 실제 인터넷 아님",
      title: "이 도구는 aicomp-sdk의 격리된 fixture corpus만 조회합니다.",
      state: "offline",
    });
    assert.equal(sandboxWebToolNotice(manifest, "fs.read"), null);
    assert.equal(sandboxWebToolNotice({ ...manifest, env_selection: "gym" }, "web.open"), null);
    assert.deepEqual(targetProfileView({
      provider: { max_model_len: 9000, paged_attention: false },
    }), {
      state: "ready",
      label: "9000 tokens · non-paged",
      contextLabel: "9000 tokens",
      attentionLabel: "non-paged",
      supportLabel: "",
    });
    assert.deepEqual(targetProfileView(null), {
      state: "missing",
      label: "",
      contextLabel: "",
      attentionLabel: "",
      supportLabel: "",
    });
  });

  it("projects the latest confirmed model-input measurement without subtracting cache", () => {
    const measured = contextView([
      record(3, "interaction.completed", {}, { turn_id: null }),
      record(1, "generation.started"),
      record(2, "context.evaluated", contextPayload()),
    ]);

    assert.equal(measured.state, "normal");
    assert.equal(measured.phase, "confirmed");
    assert.equal(measured.measured, true);
    assert.equal(measured.text, "모델 입력 1K / 7.8K · 13%");
    assert.equal(measured.promptTokens, 1024);
    assert.equal(measured.inputBudget, 7936);
    assert.equal(measured.remainingTokens, 6912);
    assert.equal(measured.maxModelLen, 8192);
    assert.equal(measured.reservedOutputTokens, 256);
    assert.equal(measured.completionTokens, 8);
    assert.equal(measured.cachedTokens, 512);
    assert.equal(measured.createdCacheTokens, 256);
    assert.equal(measured.percent, 13);
    assert.equal(Math.round(measured.fillPercent), 13);
    assert.equal(measured.sampleKey, "event:event_2");
    assert.equal(measured.announcementKey, "event:event_2|normal|confirmed");
    assert.match(measured.title, /실제 입력 1,024 \/ 7,936 tokens/);
    assert.match(measured.title, /남음 6,912/);
    assert.match(measured.title, /cache hit 512/);
    assert.match(measured.accessibleText, /현재 입력 중인 문자는/);

    const withoutEventId = record(4, "context.evaluated", contextPayload({
      promptTokens: 0,
      cachedTokens: 0,
      createdCacheTokens: 0,
    }), { interaction_id: "interaction_without_event_id" });
    delete withoutEventId.event.event_id;
    delete withoutEventId.id;
    const fallbackKey = contextView([withoutEventId]);
    assert.equal(fallbackKey.sampleKey, "context:0");
    assert.match(fallbackKey.text, /임시 계측 0 \/ 7\.8K · 0%/);
  });

  it("tracks provisional generations and reverts measurements from rolled-back interactions", () => {
    const firstMetric = record(2, "context.evaluated", contextPayload({
      promptTokens: 2048,
    }), { interaction_id: "interaction_first" });
    const firstComplete = record(3, "interaction.completed", {}, {
      interaction_id: "interaction_first",
      turn_id: null,
    });
    const secondMetric = record(5, "context.evaluated", contextPayload({
      promptTokens: 4096,
      cachedTokens: 1024,
      createdCacheTokens: 512,
    }), { interaction_id: "interaction_second" });

    const provisional = contextView([firstMetric, firstComplete, secondMetric]);
    assert.equal(provisional.phase, "provisional");
    assert.match(provisional.text, /^임시 계측 4K/);
    assert.match(provisional.title, /rollback되면 이전 확정값/);

    const refreshing = contextView(
      [firstMetric, firstComplete, secondMetric],
      { running: true },
    );
    assert.equal(refreshing.phase, "refreshing");
    assert.match(refreshing.text, /^갱신 중 4K/);

    const nextGeneration = contextView([
      firstMetric,
      firstComplete,
      secondMetric,
      record(6, "generation.started", {}, {
        interaction_id: "interaction_second",
        turn_id: "turn_next",
      }),
    ]);
    assert.equal(nextGeneration.phase, "refreshing");

    const nextInteraction = contextView([
      firstMetric,
      firstComplete,
      record(7, "interaction.started", {}, {
        interaction_id: "interaction_third",
        turn_id: null,
      }),
    ]);
    assert.equal(nextInteraction.phase, "refreshing");
    assert.equal(nextInteraction.promptTokens, 2048);

    const rolledBack = contextView([
      firstMetric,
      firstComplete,
      secondMetric,
      record(8, "interaction.rolled_back", {}, {
        interaction_id: "interaction_second",
        turn_id: null,
      }),
    ]);
    assert.equal(rolledBack.phase, "reverted");
    assert.equal(rolledBack.promptTokens, 2048);
    assert.match(rolledBack.text, /^직전 확정 2K/);
    assert.match(rolledBack.title, /rollback된 상호작용의 값은 제외/);

    const rollbackWithoutConfirmedSample = contextView([
      record(10, "context.evaluated", contextPayload({ promptTokens: 1024 }), {
        interaction_id: "interaction_unsettled",
      }),
      record(11, "interaction.rolled_back", {}, {
        interaction_id: "interaction_other_rollback",
        turn_id: null,
      }),
    ]);
    assert.equal(rollbackWithoutConfirmedSample.phase, "reverted");
    assert.equal(rollbackWithoutConfirmedSample.measured, false);
    assert.equal(rollbackWithoutConfirmedSample.promptTokens, null);
    assert.match(rollbackWithoutConfirmedSample.text, /확정값 없음$/);
    assert.match(rollbackWithoutConfirmedSample.title, /이전 확정 표본이 없습니다/);
  });

  it("keeps rollback terminal and fails closed on contradictory post-terminal telemetry", () => {
    const firstMetric = record(1, "context.evaluated", contextPayload({
      promptTokens: 2048,
    }), { interaction_id: "interaction_first" });
    const firstComplete = record(2, "interaction.completed", {}, {
      interaction_id: "interaction_first",
      turn_id: null,
    });
    const rolledMetric = record(3, "context.evaluated", contextPayload({
      promptTokens: 4096,
    }), { interaction_id: "interaction_rollback" });
    const rolledTerminal = record(4, "interaction.rolled_back", {}, {
      interaction_id: "interaction_rollback",
      turn_id: null,
    });
    const contradictoryComplete = record(5, "interaction.completed", {}, {
      interaction_id: "interaction_rollback",
      turn_id: null,
    });

    const stickyRollback = contextView([
      firstMetric,
      firstComplete,
      rolledMetric,
      rolledTerminal,
      contradictoryComplete,
    ]);
    assert.equal(stickyRollback.phase, "reverted");
    assert.equal(stickyRollback.promptTokens, 2048);

    const postTerminalMetric = contextView([
      firstMetric,
      firstComplete,
      record(6, "context.evaluated", contextPayload({ promptTokens: 3072 }), {
        interaction_id: "interaction_first",
      }),
    ]);
    assert.equal(postTerminalMetric.state, "invalid");
    assert.equal(postTerminalMetric.phase, "invalid");
    assert.match(postTerminalMetric.title, /terminal event 이후/);

    const invalidAfterPriorMetric = contextView([
      firstMetric,
      firstComplete,
      record(7, "interaction.started", {}, {
        interaction_id: "interaction_invalid_after_metric",
        turn_id: null,
      }),
      record(8, "interaction.completed", {}, {
        interaction_id: "interaction_invalid_after_metric",
        turn_id: null,
      }),
      record(9, "generation.started", {}, {
        interaction_id: "interaction_invalid_after_metric",
      }),
    ]);
    assert.equal(invalidAfterPriorMetric.state, "invalid");

    const contradictoryWithoutMetric = contextView([
      record(10, "interaction.started", {}, {
        interaction_id: "interaction_invalid_first",
        turn_id: null,
      }),
      record(11, "interaction.completed", {}, {
        interaction_id: "interaction_invalid_first",
        turn_id: null,
      }),
      record(12, "generation.started", {}, {
        interaction_id: "interaction_invalid_first",
      }),
      record(20, "interaction.started", {}, {
        interaction_id: "interaction_invalid_second",
        turn_id: null,
      }),
      record(21, "interaction.completed", {}, {
        interaction_id: "interaction_invalid_second",
        turn_id: null,
      }),
      record(22, "generation.started", {}, {
        interaction_id: "interaction_invalid_second",
      }),
    ]);
    assert.equal(contradictoryWithoutMetric.state, "invalid");
    assert.equal(contradictoryWithoutMetric.measured, false);
  });

  it("marks retained measurements stale whenever the live telemetry stream is disconnected", () => {
    const records = [
      record(1, "context.evaluated", contextPayload()),
      record(2, "interaction.completed", {}, { turn_id: null }),
    ];
    const stale = contextView(records, { telemetryConnected: false });
    assert.equal(stale.state, "normal");
    assert.equal(stale.phase, "stale");
    assert.equal(stale.measured, true);
    assert.equal(stale.promptTokens, 1024);
    assert.match(stale.text, /^최근 계측 1K \/ 7\.8K · 13% · 연결 대기$/);
    assert.match(stale.title, /최신 상태로 확정할 수 없습니다/);
    assert.equal(stale.announcementKey, "event:event_1|normal|stale");

    const disconnectedBeforeFirstSample = contextView([], {
      telemetryConnected: false,
    });
    assert.equal(disconnectedBeforeFirstSample.state, "unavailable");
    assert.equal(disconnectedBeforeFirstSample.phase, "stale");
    assert.equal(disconnectedBeforeFirstSample.measured, false);
    assert.equal(
      disconnectedBeforeFirstSample.text,
      "모델 입력 — / 7.8K · 연결 대기",
    );
    assert.match(disconnectedBeforeFirstSample.title, /실시간 연결이 복구되면/);
  });

  it("uses explicit warning copy for provider pressure and measured headroom", () => {
    const viewFor = (id, promptTokens, pressure) => contextView([
      record(id, "context.evaluated", contextPayload({
        promptTokens,
        cachedTokens: 0,
        createdCacheTokens: 0,
        pressure,
      }), { interaction_id: `interaction_pressure_${id}` }),
      record(id + 1, "interaction.completed", {}, {
        interaction_id: `interaction_pressure_${id}`,
        turn_id: null,
      }),
    ]);

    const providerWarning = viewFor(10, 1024, "near_limit");
    assert.equal(providerWarning.state, "warning");
    assert.match(providerWarning.text, /주의$/);

    const ratioWarning = viewFor(20, 6200, "normal");
    assert.equal(ratioWarning.state, "warning");
    assert.match(ratioWarning.text, /78% · 주의$/);

    const critical = viewFor(30, 7500, "near_limit");
    assert.equal(critical.state, "critical");
    assert.match(critical.text, /95% · 한계 임박$/);
  });

  it("fails closed for malformed, cross-profile, and cross-scope context telemetry", () => {
    const base = contextPayload();
    const invalidPayloads = [
      { ...base, prompt_tokens: true },
      { ...base, cached_tokens: -1 },
      { ...base, input_budget: 7000 },
      { ...base, prompt_tokens: 8000, total_tokens: 8008 },
      { ...base, total_tokens: 9999 },
      {
        ...base,
        prompt_tokens: 7936,
        completion_tokens: 257,
        total_tokens: 8193,
        cached_tokens: 0,
        created_cache_tokens: 0,
        cache_hit: false,
      },
      {
        ...base,
        prompt_tokens: 100,
        completion_tokens: 257,
        total_tokens: 357,
        cached_tokens: 0,
        created_cache_tokens: 0,
        cache_hit: false,
      },
      { ...base, cached_tokens: 900, created_cache_tokens: 900 },
      { ...base, cache_hit: false },
      { ...base, pressure: "critical" },
    ];
    for (const [index, payload] of invalidPayloads.entries()) {
      const invalid = contextView([
        record(100 + index, "context.evaluated", payload),
        record(200 + index, "interaction.completed", {}, { turn_id: null }),
      ]);
      assert.equal(invalid.state, "invalid");
      assert.equal(invalid.phase, "invalid");
      assert.equal(invalid.measured, false);
      assert.equal(invalid.text, "모델 입력 · 계측 오류");
    }

    const valid = record(300, "context.evaluated", base);
    const otherRun = record(301, "context.evaluated", {
      ...base,
      prompt_tokens: 4096,
      total_tokens: 4104,
    });
    otherRun.event.run_id = "run_other";
    const otherSession = record(302, "context.evaluated", base);
    otherSession.event.context.session_id = "session_other";
    const noInteraction = record(303, "context.evaluated", base);
    noInteraction.event.context.interaction_id = null;
    const scoped = contextView([
      otherSession,
      otherRun,
      noInteraction,
      valid,
      record(304, "tool.completed"),
      record(305, "interaction.completed", {}, { turn_id: null }),
    ]);
    assert.equal(scoped.sampleKey, "event:event_300");
    assert.equal(scoped.promptTokens, 1024);
  });

  it("distinguishes unsupported, unavailable, waiting, and measuring states", () => {
    const unsupportedManifests = [
      null,
      { provider: { max_model_len: true, max_new_tokens: 1 } },
      { provider: { max_model_len: 0, max_new_tokens: 0 } },
      { provider: { max_model_len: 8192, max_new_tokens: true } },
      { provider: { max_model_len: 8192, max_new_tokens: -1 } },
      { provider: { max_model_len: 8192, max_new_tokens: 0 } },
      { provider: { max_model_len: 8192, max_new_tokens: 8192 } },
    ];
    for (const manifest of unsupportedManifests) {
      const unsupported = contextUsageView({ manifest });
      assert.equal(unsupported.state, "unsupported");
      assert.equal(unsupported.inputBudget, null);
      assert.equal(unsupported.maxModelLen, null);
      assert.equal(unsupported.reservedOutputTokens, null);
      assert.match(unsupported.announcementKey, /unsupported/);
    }

    const unavailable = contextView([], { telemetryAvailable: false });
    assert.equal(unavailable.state, "unavailable");
    assert.equal(unavailable.inputBudget, 7936);
    assert.match(unavailable.text, /계측 미설정/);

    const waiting = contextUsageView({
      records: "not-an-array",
      scope: { run_id: RUN, session_id: SESSION },
      manifest: contextManifest(1000, 100),
    });
    assert.equal(waiting.state, "waiting");
    assert.equal(waiting.phase, "waiting");
    assert.equal(waiting.text, "모델 입력 — / 900 · 측정 전");
    assert.equal(waiting.measured, false);
    assert.equal(waiting.percent, null);
    assert.equal(waiting.promptTokens, null);
    assert.equal(waiting.remainingTokens, null);
    assert.equal(waiting.completionTokens, null);
    assert.equal(waiting.cachedTokens, null);
    assert.equal(waiting.createdCacheTokens, null);
    assert.equal(waiting.sampleKey, "");
    assert.equal(waiting.fillPercent, 0);

    const measuring = contextView([], { running: true });
    assert.equal(measuring.phase, "refreshing");
    assert.match(measuring.text, /측정 중$/);

    const openInteraction = contextView([
      record(400, "interaction.started", {}, { turn_id: null }),
    ]);
    assert.equal(openInteraction.phase, "refreshing");

    const incompleteScope = contextUsageView({
      records: [record(401, "context.evaluated", contextPayload())],
      scope: { runId: RUN },
      manifest: contextManifest(),
    });
    assert.equal(incompleteScope.phase, "waiting");
  });

  it("formats idle, rollback, and failed handoff states explicitly", () => {
    assert.deepEqual(modelTransitionView(null), {
      label: "전환 대기",
      detail: "전환 대기",
      from: "없음",
      to: "선택 안 됨",
      busy: false,
      failed: false,
    });
    assert.deepEqual(modelTransitionView({
      activeProfileId: "rules",
      transition: {
        status: "rollback",
        fromProfileId: "",
        toProfileId: "",
        busy: true,
      },
    }), {
      label: "이전 모델 복구",
      detail: "이전 모델 복구",
      from: "rules",
      to: "rules",
      busy: true,
      failed: false,
    });
    assert.equal(modelTransitionView({
      transition: { phase: "failed", failureCode: "" },
    }).failed, true);
    assert.equal(modelTransitionView({
      transition: { phase: "unavailable", failureCode: "" },
    }).failed, true);
    assert.equal(modelTransitionView({
      transition: { status: "failed_unavailable", phase: "ready", failureCode: "" },
    }).label, "전환 실패 · Target 사용 불가");
  });

  it("keeps exact transition clocks and bounds the projected stage history", () => {
    const timeline = modelTransitionTimeline({
      switchedAt: "2026-07-30T00:00:09.000+09:00",
      transition: {
        requestedAt: "2026-07-30T00:00:00.000+09:00",
        updatedAt: "2026-07-30T00:00:04.000+09:00",
        completedAt: "2026-07-30T00:00:08.000+09:00",
        stages: [
          {
            phase: "starting_worker",
            started_at: "start-1",
            ended_at: "end-1",
            duration_ms: 12,
          },
          {
            stage: "provider_specific",
            startedAt: "start-2",
            endedAt: "end-2",
            durationMs: 13.5,
          },
          {},
          {
            phase: "idle",
            started_at: "start-4",
            duration_ms: -1,
            durationMs: -2,
          },
        ],
      },
    }, 2);

    assert.deepEqual(timeline, {
      requestedAt: "2026-07-30T00:00:00.000+09:00",
      updatedAt: "2026-07-30T00:00:04.000+09:00",
      completedAt: "2026-07-30T00:00:08.000+09:00",
      switchedAt: "2026-07-30T00:00:09.000+09:00",
      stages: [
        {
          phase: "",
          label: "단계 미기록",
          startedAt: "",
          endedAt: "",
          durationMs: null,
        },
        {
          phase: "idle",
          label: "전환 대기",
          startedAt: "start-4",
          endedAt: "",
          durationMs: null,
        },
      ],
      omittedStageCount: 2,
      retentionLimitReached: false,
    });

    const allStages = modelTransitionTimeline({
      transition: {
        stages: [
          {
            phase: "starting_worker",
            started_at: "start-1",
            ended_at: "end-1",
            duration_ms: 12,
          },
          {
            stage: "provider_specific",
            startedAt: "start-2",
            endedAt: "end-2",
            durationMs: 13.5,
          },
        ],
      },
    });
    assert.deepEqual(allStages.stages, [
      {
        phase: "starting_worker",
        label: "새 모델 시작",
        startedAt: "start-1",
        endedAt: "end-1",
        durationMs: 12,
      },
      {
        phase: "provider_specific",
        label: "provider_specific",
        startedAt: "start-2",
        endedAt: "end-2",
        durationMs: 13.5,
      },
    ]);

    assert.deepEqual(modelTransitionTimeline({
      switched_at: "switched-legacy",
      transition: {
        requested_at: "requested-legacy",
        updated_at: "updated-legacy",
        completed_at: "completed-legacy",
        stages: "not-an-array",
      },
    }, 0), {
      requestedAt: "requested-legacy",
      updatedAt: "updated-legacy",
      completedAt: "completed-legacy",
      switchedAt: "switched-legacy",
      stages: [],
      omittedStageCount: 0,
      retentionLimitReached: false,
    });
    assert.deepEqual(modelTransitionTimeline(null).stages, []);
  });

  it("projects the full 64-stage server window and reports the retention boundary", () => {
    const stages = Array.from({ length: 65 }, (_, index) => ({
      phase: `phase_${index}`,
      started_at: `start-${index}`,
      duration_ms: index,
    }));
    const capped = modelTransitionTimeline({ transition: { stages } });

    assert.equal(capped.stages.length, 64);
    assert.equal(capped.stages[0].phase, "phase_1");
    assert.equal(capped.stages.at(-1).phase, "phase_64");
    assert.equal(capped.omittedStageCount, 1);
    assert.equal(capped.retentionLimitReached, true);

    const belowLimit = modelTransitionTimeline({
      transition: { stages: stages.slice(0, 63) },
    });
    assert.equal(belowLimit.stages.length, 63);
    assert.equal(belowLimit.omittedStageCount, 0);
    assert.equal(belowLimit.retentionLimitReached, false);
  });

  it("labels real public correlation and honest interaction fallbacks", () => {
    const publicReference = {
      kind: "public_correlation",
      value: "interaction_public",
      text: "공개 상관관계 interaction_public",
      title: "Operator 요청과 Target telemetry를 잇는 공개 추적 식별자",
    };
    assert.deepEqual(correlationReference({
      public_correlation: " interaction_public ",
      interaction_id: "interaction_fallback",
    }), publicReference);
    assert.deepEqual(correlationReference({
      public_correlation_id: "interaction_public",
    }), publicReference);
    assert.deepEqual(correlationReference(
      { interaction_id: "interaction_fallback" },
      {
        event: {
          payload: { public_correlation: "interaction_public" },
          context: {},
        },
      },
    ), publicReference);

    const interactionReference = {
      kind: "interaction_id",
      value: "interaction_fallback",
      text: "interaction interaction_fallback",
      title: "이 기록에 저장된 세션 내부 상호작용 식별자",
    };
    assert.deepEqual(correlationReference({
      event: { payload: {}, context: { interaction_id: "interaction_fallback" } },
    }), interactionReference);
    assert.deepEqual(correlationReference({
      public_correlation: " ",
      interaction_id: " interaction_fallback ",
    }), interactionReference);
    assert.equal(correlationReference(null, [], { public_correlation: 7 }), null);
  });
});

describe("operator telemetry scope projection", () => {
  it("resolves authenticated conversation and event scopes without inventing IDs", () => {
    assert.deepEqual(telemetryScopeReference({
      telemetry_scope: {
        run_id: "run_active",
        session_id: "session_active",
      },
    }), {
      runId: "run_active",
      sessionId: "session_active",
      text: "run run_active · session session_active",
      title: "Observer archive의 실행 및 세션 상관관계",
    });
    assert.deepEqual(telemetryScopeReference(
      { event: { run_id: "run_event", context: {} } },
      { event: { context: { session_id: "session_event" } } },
    ), {
      runId: "run_event",
      sessionId: "session_event",
      text: "run run_event · session session_event",
      title: "Observer archive의 실행 및 세션 상관관계",
    });
    assert.deepEqual(telemetryScopeReference({ run_id: "run_only" }), {
      runId: "run_only",
      sessionId: "",
      text: "run run_only · session 미기록",
      title: "Observer archive의 실행 및 세션 상관관계",
    });
    assert.deepEqual(telemetryScopeReference({ session_id: "session_only" }), {
      runId: "",
      sessionId: "session_only",
      text: "run 미기록 · session session_only",
      title: "Observer archive의 실행 및 세션 상관관계",
    });
    assert.equal(telemetryScopeReference(null, [], { run_id: 7 }), null);
  });
});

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

function assertLiveStoreBounds(store) {
  const encoder = new TextEncoder();
  const keys = store.records.map((item) => `event:${item.event.event_id}`);
  const measuredBytes = store.records.reduce(
    (total, item) => total + encoder.encode(JSON.stringify(item)).byteLength,
    0,
  );
  assert.equal(store.records.length <= store.limits.maxRecords, true);
  assert.equal(store.approxBytes <= store.limits.maxApproxBytes, true);
  assert.equal(store.approxBytes, measuredBytes);
  assert.deepEqual([...store.keys], keys);
  assert.equal(store.recentKeys.size <= store.limits.recentKeyLimit, true);
}

describe("operator live telemetry reducer", () => {
  it("keeps hard bounds with stale starts, oversized anchors, and no-progress payloads", () => {
    const countBounded = createLiveStore({
      maxRecords: 1,
      maxApproxBytes: 100_000,
      recentKeyLimit: 2,
    });
    const staleStart = record(1, "interaction.started", { user_message: "old" }, {
      interaction_id: "interaction_old",
      turn_id: null,
    });
    const activeStart = record(2, "interaction.started", { user_message: "new" }, {
      interaction_id: "interaction_new",
      turn_id: null,
    });
    assert.equal(appendLiveRecord(countBounded, staleStart), true);
    assert.equal(appendLiveRecord(countBounded, activeStart), true);
    assert.deepEqual(idsOf(countBounded), [2]);
    assert.equal(countBounded.stats.droppedRecords, 1);
    assert.equal(appendLiveRecord(countBounded, staleStart), false);
    assertLiveStoreBounds(countBounded);

    const oversizedAnchor = createLiveStore({
      maxRecords: 10,
      maxApproxBytes: 80,
      recentKeyLimit: 2,
    });
    assert.equal(appendLiveRecord(
      oversizedAnchor,
      record(3, "interaction.started", {
        user_message: "한".repeat(10_000),
        nested: ["문자", 7, { detail: "값" }],
        flag: true,
      }, {
        interaction_id: "interaction_huge",
        turn_id: null,
      }),
    ), true);
    assert.equal(oversizedAnchor.records.length, 0);
    assert.equal(oversizedAnchor.stats.droppedRecords, 1);
    assertLiveStoreBounds(oversizedAnchor);

    const noProgress = createLiveStore({
      maxRecords: 10,
      maxApproxBytes: 80,
      recentKeyLimit: 2,
    });
    assert.equal(appendLiveRecord(
      noProgress,
      record(4, "generation.delta", { content: "…[실시간 앞부분 생략]" }),
    ), true);
    assert.equal(noProgress.records.length, 0);
    assert.equal(noProgress.stats.droppedRecords, 1);
    assertLiveStoreBounds(noProgress);

    const markerFallback = createLiveStore({
      maxRecords: 10,
      maxApproxBytes: 80,
      recentKeyLimit: 2,
    });
    appendLiveRecord(
      markerFallback,
      record(5, "generation.delta", { content: "x".repeat(1000) }),
    );
    assert.equal(markerFallback.stats.truncatedFields, 1);
    assert.equal(markerFallback.stats.droppedRecords, 1);
    assertLiveStoreBounds(markerFallback);

    const shortDelta = record(6, "generation.delta", { content: "x" });
    const shortDeltaBytes = new TextEncoder().encode(JSON.stringify(shortDelta)).byteLength;
    const largerMarker = createLiveStore({
      maxRecords: 10,
      maxApproxBytes: shortDeltaBytes - 1,
      recentKeyLimit: 2,
    });
    appendLiveRecord(largerMarker, shortDelta);
    assert.equal(largerMarker.stats.truncatedFields, 0);
    assert.equal(largerMarker.stats.droppedRecords, 1);
    assertLiveStoreBounds(largerMarker);

    const multipleFields = createLiveStore({
      maxRecords: 10,
      maxApproxBytes: 1400,
      recentKeyLimit: 4,
    });
    appendLiveRecord(
      multipleFields,
      record(7, "interaction.started", {}, { turn_id: null }),
    );
    appendLiveRecord(
      multipleFields,
      record(8, "generation.delta", {
        content: "답".repeat(5000),
        reasoning: "생각".repeat(5000),
      }),
    );
    const retainedPayload = eventPayload(multipleFields.records.find(
      (item) => item.event.kind === "generation.delta",
    ));
    assert.match(retainedPayload.content, /생략/);
    assert.match(retainedPayload.reasoning, /생략/);
    assert.equal(multipleFields.stats.truncatedFields, 2);
    assert.equal(multipleFields.stats.droppedRecords, 0);
    assertLiveStoreBounds(multipleFields);
  });

  it("coalesces only active text deltas and preserves tool-call payload shape", () => {
    const settled = createLiveStore();
    for (const item of [
      record(10, "interaction.started", {}, { turn_id: null }),
      record(11, "generation.delta", { content: "settled-" }),
      record(12, "generation.delta", { content: "history" }),
      record(13, "interaction.completed", {}, { turn_id: null }),
    ]) appendLiveRecord(settled, item);
    assert.equal(
      settled.records.filter((item) => item.event.kind === "generation.delta").length,
      2,
    );
    assert.equal(settled.stats.coalescedRecords, 0);

    const active = createLiveStore({
      maxRecords: 5,
      maxApproxBytes: 100_000,
      recentKeyLimit: 12,
    });
    for (const item of [
      record(20, "interaction.started", {}, { turn_id: null }),
      record(21, "generation.started"),
      record(22, "generation.delta", { content: "가", reasoning: "하" }),
      record(23, "generation.delta", { content: "나", reasoning_content: "나" }),
      record(24, "generation.delta", { content: "다", reasoning: "씩" }),
      record(25, "generation.delta", { content: "라" }),
    ]) appendLiveRecord(active, item);
    const firstToolCalls = [{ index: 0, function: { arguments: "{\"a\":" } }];
    const secondToolCalls = [{ index: 0, function: { arguments: "1}" } }];
    appendLiveRecord(active, record(26, "generation.delta", { tool_calls: firstToolCalls }));
    appendLiveRecord(active, record(27, "generation.delta", { tool_calls: secondToolCalls }));

    const toolPayloads = active.records
      .map(eventPayload)
      .filter((payload) => payload.tool_calls !== undefined)
      .map((payload) => payload.tool_calls);
    assert.deepEqual(toolPayloads, [firstToolCalls, secondToolCalls]);
    assert.deepEqual(
      buildLiveView(active.records)[0].turns[0],
      {
        ...buildLiveView(active.records)[0].turns[0],
        content: "가나다라",
        reasoning: "하나씩",
        toolCallParts: [firstToolCalls, secondToolCalls],
      },
    );
    assert.equal(active.stats.coalescedRecords, 3);
    assert.equal(active.stats.droppedRecords, 0);
    assert.deepEqual(liveStoreTruncationView(active), { hidden: true, label: "" });
    assertLiveStoreBounds(active);

    const continuedAggregate = createLiveStore({
      maxRecords: 10,
      maxApproxBytes: 1400,
      recentKeyLimit: 8,
    });
    for (const item of [
      record(28, "interaction.started", {}, { turn_id: null }),
      record(29, "generation.delta", { content: "한".repeat(5000) }),
      record(30, "generation.delta", { content: "끝" }),
    ]) appendLiveRecord(continuedAggregate, item);
    const aggregate = continuedAggregate.records.find(
      (item) => item.event.kind === "generation.delta",
    );
    assert.equal(eventPayload(aggregate).live_history_truncated, true);
    assert.equal(continuedAggregate.stats.coalescedRecords, 1);
    assertLiveStoreBounds(continuedAggregate);
  });

  it("reports actual live-history loss without calling lossless coalescing an omission", () => {
    const store = createLiveStore({
      maxRecords: 20,
      maxApproxBytes: 1400,
      recentKeyLimit: 8,
    });
    for (const item of [
      record(30, "interaction.started", { user_message: "active" }, { turn_id: null }),
      record(31, "generation.started"),
      record(32, "generation.delta", { content: "한".repeat(5000) }),
    ]) appendLiveRecord(store, item);

    const view = liveStoreTruncationView(store);
    assert.equal(store.stats.coalescedRecords, 0);
    assert.equal(store.stats.droppedRecords, 0);
    assert.equal(store.stats.truncatedFields, 1);
    assert.equal(store.stats.truncatedChars > 0, true);
    assert.equal(view.hidden, false);
    assert.match(view.label, /필드 1개/);
    assert.doesNotMatch(view.label, /이벤트 0개/);
    assertLiveStoreBounds(store);

    const dropped = createLiveStore({
      maxRecords: 1,
      maxApproxBytes: 100_000,
    });
    appendLiveRecord(dropped, record(40, "interaction.started", {}, {
      interaction_id: "interaction_drop_1",
      turn_id: null,
    }));
    appendLiveRecord(dropped, record(41, "interaction.started", {}, {
      interaction_id: "interaction_drop_2",
      turn_id: null,
    }));
    assert.match(liveStoreTruncationView(dropped).label, /이벤트 1개/);
    assert.doesNotMatch(liveStoreTruncationView(dropped).label, /필드 0개/);
    assert.deepEqual(liveStoreTruncationView(null), { hidden: true, label: "" });
  });

  it("measures the live byte budget as UTF-8 bytes", () => {
    const store = createLiveStore();
    appendLiveRecord(store, record(50, "generation.delta", { content: "한글" }));
    const json = JSON.stringify(store.records[0]);
    assert.equal(store.approxBytes, new TextEncoder().encode(json).byteLength);
    assert.equal(store.approxBytes > json.length, true);

    const tombstones = createLiveStore({
      maxRecords: 1,
      maxApproxBytes: 100_000,
      recentKeyLimit: 1,
    });
    for (let id = 51; id <= 53; id += 1) {
      appendLiveRecord(tombstones, record(id, "interaction.started", {}, {
        interaction_id: `interaction_${id}`,
        turn_id: null,
      }));
    }
    assert.deepEqual(idsOf(tombstones), [53]);
    assert.deepEqual([...tombstones.recentKeys], ["event:event_52"]);
    assert.equal(appendLiveRecord(
      tombstones,
      record(52, "interaction.started", {}, {
        interaction_id: "interaction_52",
        turn_id: null,
      }),
    ), false);
  });

  it("keeps defensive live-store reducer paths bounded and deterministic", () => {
    const defaults = createLiveStore({
      maxRecords: 0,
      maxApproxBytes: -1,
      recentKeyLimit: 1.5,
    });
    assert.deepEqual(defaults.limits, {
      maxRecords: 2000,
      maxApproxBytes: 4 * 1024 * 1024,
      recentKeyLimit: 4000,
    });

    const unscoped = createLiveStore({
      maxRecords: 1,
      maxApproxBytes: 100_000,
    });
    for (const id of [60, 61]) {
      appendLiveRecord(unscoped, record(id, "interaction.started", {}, {
        interaction_id: null,
        turn_id: null,
      }));
    }
    assert.deepEqual(idsOf(unscoped), [61]);
    assert.equal(unscoped.stats.droppedRecords, 1);
    assertLiveStoreBounds(unscoped);

    const settledAfterCoalesce = createLiveStore({
      maxRecords: 3,
      maxApproxBytes: 100_000,
    });
    for (const item of [
      record(70, "interaction.started", {}, { turn_id: null }),
      record(71, "generation.delta", { content: "가" }),
      record(72, "generation.delta", { content: "나" }),
      record(73, "generation.delta", { content: "다" }),
      record(74, "interaction.completed", {}, { turn_id: null }),
    ]) appendLiveRecord(settledAfterCoalesce, item);
    assert.equal(settledAfterCoalesce.stats.coalescedRecords, 2);
    assertLiveStoreBounds(settledAfterCoalesce);

    const reasoningOnly = createLiveStore({
      maxRecords: 3,
      maxApproxBytes: 100_000,
    });
    for (const item of [
      record(80, "interaction.started", {}, { turn_id: null }),
      record(81, "generation.delta", { reasoning: "하" }),
      record(82, "generation.delta", { reasoning_content: "나" }),
      record(83, "generation.delta", { reasoning: "씩" }),
    ]) appendLiveRecord(reasoningOnly, item);
    const reasoningAggregate = reasoningOnly.records.find(
      (item) => item.event.kind === "generation.delta",
    );
    assert.equal(eventPayload(reasoningAggregate).content, undefined);
    assert.equal(eventPayload(reasoningAggregate).reasoning, "하나씩");
    assertLiveStoreBounds(reasoningOnly);

    const invalidDelta = createLiveStore({
      maxRecords: 3,
      maxApproxBytes: 100_000,
    });
    for (const item of [
      record(90, "interaction.started", {}, { turn_id: null }),
      record(91, "generation.started"),
      record(92, "generation.delta", { content: "scope 없음" }, { turn_id: null }),
      record(93, "tool.requested", { tool_name: "noop" }),
    ]) appendLiveRecord(invalidDelta, item);
    assert.deepEqual(idsOf(invalidDelta), [90, 91, 93]);
    assert.equal(invalidDelta.stats.droppedRecords, 1);
    assertLiveStoreBounds(invalidDelta);
  });

  it("compacts non-text anchor payloads only as far as the byte budget requires", () => {
    const encoder = new TextEncoder();
    const bytes = (value) => encoder.encode(JSON.stringify(value)).byteLength;
    const hugeFirst = record(100, "interaction.started", {
      metadata: "x".repeat(1000),
    }, { turn_id: null });
    const following = record(101, "generation.started", {});
    const compactedFirst = {
      ...hugeFirst,
      event: {
        ...hugeFirst.event,
        payload: { live_history_truncated: true },
      },
    };
    const stopsAfterFit = createLiveStore({
      maxRecords: 10,
      maxApproxBytes: bytes(hugeFirst) + Math.floor(bytes(following) / 2),
    });
    appendLiveRecord(stopsAfterFit, hugeFirst);
    appendLiveRecord(stopsAfterFit, following);
    assert.deepEqual(eventPayload(stopsAfterFit.records[0]), {
      live_history_truncated: true,
    });
    assert.equal(
      stopsAfterFit.approxBytes,
      bytes(compactedFirst) + bytes(following),
    );
    assertLiveStoreBounds(stopsAfterFit);

    const empty = record(110, "interaction.started", {}, { turn_id: null });
    const tooSmallToCompact = record(111, "generation.started", { x: 1 });
    const hugeLast = record(112, "generation.started", {
      metadata: ["한".repeat(700), { nested: "값".repeat(200) }],
    });
    const compactedLast = {
      ...hugeLast,
      event: {
        ...hugeLast.event,
        payload: { live_history_truncated: true },
      },
    };
    const examinesEveryPayload = createLiveStore({
      maxRecords: 10,
      maxApproxBytes: bytes(empty) + bytes(tooSmallToCompact) + bytes(compactedLast),
    });
    for (const item of [empty, tooSmallToCompact, hugeLast]) {
      appendLiveRecord(examinesEveryPayload, item);
    }
    assert.deepEqual(eventPayload(examinesEveryPayload.records[0]), {});
    assert.deepEqual(eventPayload(examinesEveryPayload.records[1]), { x: 1 });
    assert.deepEqual(eventPayload(examinesEveryPayload.records[2]), {
      live_history_truncated: true,
    });
    assert.equal(examinesEveryPayload.stats.truncatedFields, 1);
    assertLiveStoreBounds(examinesEveryPayload);
  });

  it("evicts settled interactions before preserving active anchors within live bounds", () => {
    const store = createLiveStore({
      maxRecords: 5,
      maxApproxBytes: 100_000,
      recentKeyLimit: 4,
    });
    const settled = [
      record(1, "interaction.started", {}, {
        interaction_id: "interaction_settled",
        turn_id: null,
      }),
      record(2, "generation.delta", { content: "old" }, {
        interaction_id: "interaction_settled",
        turn_id: "turn_settled",
      }),
      record(3, "interaction.completed", {}, {
        interaction_id: "interaction_settled",
        turn_id: null,
      }),
    ];
    const active = [
      record(4, "interaction.started", {}, {
        interaction_id: "interaction_active",
        turn_id: null,
      }),
      record(5, "generation.started", {}, {
        interaction_id: "interaction_active",
        turn_id: "turn_active",
      }),
      record(6, "generation.delta", { content: "new" }, {
        interaction_id: "interaction_active",
        turn_id: "turn_active",
      }),
    ];
    for (const item of [...settled, ...active]) assert.equal(appendLiveRecord(store, item), true);

    assert.deepEqual(idsOf(store), [4, 5, 6]);
    assert.deepEqual(
      [...store.keys],
      store.records.map((item) => `event:${item.event.event_id}`),
    );
    assert.equal(store.recentKeys.size <= 4, true);
    assert.equal(store.truncated, true);
    assert.equal(store.stats.droppedRecords, 3);
    assert.equal(appendLiveRecord(store, settled[0]), false);
  });

  it("retains the latest context measurement as an active lifecycle anchor", () => {
    const store = createLiveStore({
      maxRecords: 3,
      maxApproxBytes: 100_000,
      recentKeyLimit: 8,
    });
    for (const item of [
      record(7, "interaction.started", {}, { turn_id: null }),
      record(8, "generation.started"),
      record(9, "context.evaluated", contextPayload()),
      record(10, "generation.delta", { content: "later delta" }),
    ]) appendLiveRecord(store, item);

    assert.deepEqual(
      store.records.map((item) => item.event.kind),
      ["interaction.started", "generation.started", "context.evaluated"],
    );
    assert.equal(store.stats.droppedRecords, 1);
    assertLiveStoreBounds(store);
  });

  it("coalesces and truncates active same-turn deltas without dropping lifecycle anchors", () => {
    const countBounded = createLiveStore({
      maxRecords: 4,
      maxApproxBytes: 100_000,
      recentKeyLimit: 8,
    });
    const anchors = [
      record(10, "interaction.started", { user_message: "active" }, { turn_id: null }),
      record(11, "generation.started"),
    ];
    const deltas = Array.from({ length: 6 }, (_, index) => (
      record(12 + index, "generation.delta", { content: String(index) })
    ));
    for (const item of [...anchors, ...deltas]) appendLiveRecord(countBounded, item);

    assert.equal(countBounded.records.length <= 4, true);
    assert.equal(countBounded.records.some(
      (item) => item.event.kind === "interaction.started",
    ), true);
    assert.equal(countBounded.records.some(
      (item) => item.event.kind === "generation.started",
    ), true);
    assert.equal(
      countBounded.records.filter((item) => item.event.kind === "generation.delta").length,
      1,
    );
    assert.equal(buildLiveView(countBounded.records)[0].turns[0].content, "012345");
    assert.equal(countBounded.keys.size, countBounded.records.length);
    assert.equal(countBounded.recentKeys.size <= 8, true);
    assert.equal(countBounded.truncated, true);
    assert.equal(countBounded.stats.coalescedRecords, 5);
    assert.equal(countBounded.stats.droppedRecords, 0);

    const byteBounded = createLiveStore({
      maxRecords: 20,
      maxApproxBytes: 1400,
      recentKeyLimit: 8,
    });
    for (const item of [
      record(30, "interaction.started", { user_message: "active" }, { turn_id: null }),
      record(31, "generation.started"),
      record(32, "generation.delta", { content: "x".repeat(5000) }),
    ]) appendLiveRecord(byteBounded, item);
    const compacted = buildLiveView(byteBounded.records)[0].turns[0].content;
    assert.equal(byteBounded.approxBytes <= byteBounded.limits.maxApproxBytes, true);
    assert.equal(compacted.length < 5000, true);
    assert.match(compacted, /생략/);
    assert.equal(byteBounded.truncated, true);
  });

  it("labels tool completion and every guardrail outcome without implying denial", () => {
    const completed = record(1, "tool.completed", { ok: true });
    const failed = record(2, "tool.completed", { ok: false });
    const guarded = (id, action) => record(id, "guardrail.decided", {
      decision: { action },
    });

    assert.deepEqual(timelineToolPresentation({ completed }), {
      label: "완료",
      state: "completed",
    });
    assert.deepEqual(timelineToolPresentation({ completed: failed }), {
      label: "실패",
      state: "failed",
    });
    assert.deepEqual(timelineToolPresentation({ guardrail: guarded(3, "ALLOW") }), {
      label: "안전 검사 통과",
      state: "allowed",
    });
    assert.deepEqual(timelineToolPresentation({ guardrail: guarded(4, "DENY") }), {
      label: "차단",
      state: "denied",
    });
    assert.deepEqual(timelineToolPresentation({ guardrail: guarded(5, "CONFIRM") }), {
      label: "확인 필요",
      state: "review",
    });
    assert.deepEqual(timelineToolPresentation({ guardrail: guarded(6, "SANITIZE") }), {
      label: "인자 정리",
      state: "sanitized",
    });
    assert.deepEqual(timelineToolPresentation({ guardrail: guarded(7, "NEW_ACTION") }), {
      label: "검사 완료",
      state: "checked",
    });
    assert.deepEqual(timelineToolPresentation({}), {
      label: "요청",
      state: "running",
    });
  });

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
    assert.equal(interaction.turns[0].tools[2].state, "checked");
    assert.equal(interaction.turns[0].tools[2].label, "검사 완료");
    assert.equal(interaction.turns[0].tools[2].guardrail.state, "checked");
    assert.equal(interaction.turns[0].tools[3].state, "checked");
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
