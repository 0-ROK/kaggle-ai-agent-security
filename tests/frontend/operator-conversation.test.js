import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  archiveContinuationSnapshotAfter,
  archiveEventPaginationView,
  advanceContinuationPrefixScan,
  captureConversationAnchor,
  continuationPrefixIdentity,
  continuationPrefixIdentityMatches,
  continuationPrefixScanRequestLimit,
  continuationPrefixScanResult,
  continuationAttemptAfter,
  continuationAttemptFromRecovery,
  continuationAttemptFromRecoveryResponse,
  continuationEligibilityAfterResponse,
  continuationEligibilityAfterTransport,
  continuationFailureSelectionMatches,
  continuationPendingView,
  continuationRecoveryView,
  continuationRequestPayload,
  continuationRequestAttempt,
  conversationAnnouncementKey,
  conversationHasServerMessage,
  conversationItemRevision,
  conversationReadFenceMatches,
  conversationScopeKey,
  conversationTimelineCapability,
  nextConversationViewport,
  projectConversationTimeline,
  reconcileKeyedConversationRows,
  restoreConversationAnchor,
  startContinuationPrefixScan,
} from "../../lab/operator/static/conversation-timeline.js";

const SNAPSHOT = `v1.Y2xhaW1z.${"s".repeat(43)}`;

const SCOPE = { runId: "run_selected", sessionId: "session_selected" };

function verdict(overrides = {}) {
  return {
    source: { run_id: "run_archive", session_id: "session_archive" },
    snapshot_cursor: 12,
    snapshot_current: true,
    lifecycle: { state: "terminal", kind: "session.deleted", cursor: 11 },
    eligible: true,
    reason_code: null,
    ...overrides,
  };
}

function record(
  id,
  kind,
  payload = {},
  {
    runId = SCOPE.runId,
    sessionId = SCOPE.sessionId,
    interactionId = "interaction_one",
    turnId = null,
    sequence = id,
  } = {},
) {
  return {
    id,
    event: {
      schema_version: 1,
      event_id: `event_${id}`,
      run_id: runId,
      sequence,
      occurred_at: `2026-07-30T00:00:${String(id).padStart(2, "0")}.000+00:00`,
      kind,
      context: {
        session_id: sessionId,
        interaction_id: interactionId,
        turn_id: turnId,
      },
      payload,
    },
  };
}

function fakeTimelineContainer() {
  return {
    children: [],
    insertBefore(node, reference) {
      const existingIndex = this.children.indexOf(node);
      if (existingIndex >= 0) this.children.splice(existingIndex, 1);
      const index = reference === null ? this.children.length : this.children.indexOf(reference);
      this.children.splice(index, 0, node);
      node.parent = this;
    },
    removeChild(node) {
      const index = this.children.indexOf(node);
      if (index >= 0) this.children.splice(index, 1);
      node.parent = null;
    },
  };
}

describe("unified Operator conversation timeline", () => {
  it("invalidates conversation reads on auth or authority mutation changes", () => {
    const fence = { authEpoch: 4, mutationEpoch: 9 };
    assert.equal(conversationReadFenceMatches(fence, {
      authEpoch: 4,
      mutationEpoch: 9,
    }), true);
    assert.equal(conversationReadFenceMatches(fence, {
      authEpoch: 5,
      mutationEpoch: 9,
    }), false);
    assert.equal(conversationReadFenceMatches(fence, {
      authEpoch: 4,
      mutationEpoch: 10,
    }), false);
    assert.equal(conversationReadFenceMatches(null, {
      authEpoch: 4,
      mutationEpoch: 9,
    }), false);
    assert.equal(conversationReadFenceMatches(fence, null), false);
    assert.equal(conversationReadFenceMatches({
      authEpoch: 4,
      mutationEpoch: -1,
    }, {
      authEpoch: 4,
      mutationEpoch: -1,
    }), false);
  });

  it("fences delayed reads on both sides of terminal model reconciliation", () => {
    const transitionRead = { authEpoch: 4, mutationEpoch: 2 };
    const terminalRead = { authEpoch: 4, mutationEpoch: 3 };

    assert.equal(conversationReadFenceMatches(transitionRead, terminalRead), false);
    assert.equal(conversationReadFenceMatches(terminalRead, terminalRead), true);
    assert.equal(conversationReadFenceMatches(terminalRead, {
      authEpoch: 4,
      mutationEpoch: 4,
    }), false);
  });

  it("revalidates a conversation response after a parallel capability request settles", () => {
    const responseFence = { authEpoch: 6, mutationEpoch: 12 };
    assert.equal(conversationReadFenceMatches(responseFence, {
      authEpoch: 6,
      mutationEpoch: 12,
    }), true);
    assert.equal(conversationReadFenceMatches(responseFence, {
      authEpoch: 6,
      mutationEpoch: 14,
    }), false);
  });

  it("applies continuation failures only to the exact request-time archive selection", () => {
    const expected = {
      archiveEpoch: 7,
      source: {
        run_id: "run_one",
        session_id: "session_one",
        snapshot: SNAPSHOT,
      },
    };
    assert.equal(continuationFailureSelectionMatches(expected, {
      archiveEpoch: 7,
      source: { ...expected.source },
    }), true);
    for (const current of [
      { ...expected, archiveEpoch: 8 },
      {
        ...expected,
        source: { ...expected.source, run_id: "run_two" },
      },
      {
        ...expected,
        source: { ...expected.source, session_id: "session_two" },
      },
      {
        ...expected,
        source: {
          ...expected.source,
          snapshot: `v1.bmV3LWNsYWltcw.${"w".repeat(43)}`,
        },
      },
      null,
    ]) {
      assert.equal(continuationFailureSelectionMatches(expected, current), false);
    }
    assert.equal(continuationFailureSelectionMatches(null, expected), false);
    assert.equal(continuationFailureSelectionMatches({
      ...expected,
      archiveEpoch: -1,
    }, {
      ...expected,
      archiveEpoch: -1,
    }), false);
  });

  it("keeps archive pagination reachable until its snapshot cursor is exhausted", () => {
    assert.deepEqual(archiveEventPaginationView({
      archiveMode: true,
      hasSession: true,
      nextCursor: "cursor_page_2",
      recordCount: 250,
      capped: false,
      loading: false,
    }), {
      hidden: false,
      disabled: false,
      label: "다음 이벤트 더 불러오기",
      note: "이벤트 250건 재구성 · 다음 기록이 있습니다.",
    });
    assert.deepEqual(archiveEventPaginationView({
      archiveMode: true,
      hasSession: true,
      nextCursor: "cursor_terminal",
      recordCount: 4000,
      capped: true,
      loading: true,
    }), {
      hidden: false,
      disabled: true,
      label: "다음 이벤트 불러오는 중…",
      note: "최근 이벤트 4,000건 표시 · 앞서 불러온 기록은 브라우저 안전 한도로 생략되었습니다.",
    });
    assert.equal(archiveEventPaginationView({
      archiveMode: true,
      hasSession: true,
      nextCursor: null,
      recordCount: 4000,
      capped: true,
    }).hidden, true);
    assert.equal(archiveEventPaginationView({
      archiveMode: false,
      hasSession: true,
      nextCursor: "cursor",
    }).hidden, true);
    assert.deepEqual(archiveEventPaginationView({
      archiveMode: true,
      hasSession: true,
      nextCursor: null,
      recordCount: -1,
    }), {
      hidden: true,
      disabled: false,
      label: "다음 이벤트 더 불러오기",
      note: "이벤트 0건 재구성",
    });
  });

  it("reuses an ambiguous continuation request identity until a definitive boundary", () => {
    let generated = 0;
    const createRequestId = () => `continue_${++generated}`;
    const source = {
      run_id: "run_one",
      session_id: "session_one",
      snapshot: SNAPSHOT,
    };
    const first = continuationRequestAttempt(null, {
      authEpoch: 7,
      source,
      createRequestId,
    });
    const retry = continuationRequestAttempt(first, {
      authEpoch: 7,
      source: { ...source },
      createRequestId,
    });
    const changedSnapshot = continuationRequestAttempt(first, {
      authEpoch: 7,
      source: {
        ...source,
        snapshot: `v1.bmV3LWNsYWltcw.${"w".repeat(43)}`,
      },
      createRequestId,
    });
    assert.equal(retry, first);
    assert.equal(changedSnapshot, first);
    assert.equal(continuationRequestPayload(changedSnapshot).source.snapshot, SNAPSHOT);
    assert.equal(generated, 1);
    assert.equal(continuationAttemptAfter(first, { status: 503 }), first);
    assert.equal(continuationAttemptAfter(first, {}), first);
    for (const code of [
      "conversation_operation_in_progress",
      "owner_cleanup_pending",
      "model_transition_in_progress",
    ]) {
      assert.equal(continuationAttemptAfter(first, { status: 409, code }), first);
    }
    assert.equal(continuationAttemptAfter(first, {
      status: 409,
      code: "unknown_conflict",
    }), first);
    for (const [status, code] of [
      [400, "invalid_continuation_request"],
      [404, "continuation_source_not_found"],
      [409, "continuation_source_ineligible"],
      [409, "continuation_request_conflict"],
      [409, "continuation_request_expired"],
      [409, "continuation_request_quota_exceeded"],
      [409, "continuation_retry_expired"],
      [502, "continuation_scope_reused"],
      [502, "continuation_state_invalid"],
      [409, "conversation_creation_cancelled"],
      [500, "invalid_continuation_state"],
      [502, "target_session_create_failed"],
    ]) {
      assert.equal(continuationAttemptAfter(first, { status, code }), null);
    }
    assert.equal(continuationAttemptAfter(first, {
      code: "target_session_create_failed",
    }), null);
    assert.equal(continuationAttemptAfter(first, { succeeded: true }), null);

    const changedSource = continuationRequestAttempt(first, {
      authEpoch: 7,
      source: {
        run_id: "run_one",
        session_id: "session_two",
        snapshot: `v1.c2Vjb25k.${"t".repeat(43)}`,
      },
      createRequestId,
    });
    const returnedToSource = continuationRequestAttempt(first, {
      authEpoch: 7,
      source: { ...source },
      createRequestId,
    });
    const changedAuth = continuationRequestAttempt(first, {
      authEpoch: 8,
      source: {
        run_id: "run_one",
        session_id: "session_two",
        snapshot: `v1.c2Vjb25k.${"t".repeat(43)}`,
      },
      createRequestId,
    });
    assert.equal(changedSource, null);
    assert.equal(returnedToSource, first);
    assert.equal(changedAuth.clientRequestId, "continue_2");
    assert.equal(continuationRequestAttempt(null, {
      authEpoch: 8,
      source: { run_id: "", session_id: "session_two" },
      createRequestId,
    }), null);
    assert.equal(continuationRequestAttempt(null, {
      authEpoch: 8,
      source: { run_id: 7, session_id: "session_two" },
      createRequestId,
    }), null);
    assert.equal(continuationRequestAttempt(null, {
      authEpoch: 8,
      source: { run_id: "run_two", session_id: 7 },
      createRequestId,
    }), null);
    assert.equal(continuationRequestAttempt(null, {
      authEpoch: 8,
      source,
    }), null);
    assert.equal(continuationRequestAttempt(null, {
      authEpoch: 8,
      source: { run_id: "run_two", session_id: "session_two" },
      createRequestId,
    }), null);
    assert.equal(continuationRequestAttempt(null, {
      authEpoch: 8,
      source: { ...source, snapshot: "not-an-envelope" },
      createRequestId,
    }), null);
    for (const invalidRequestId of [
      "",
      7,
      "한글",
      "x".repeat(129),
    ]) {
      assert.equal(continuationRequestAttempt(null, {
        authEpoch: 8,
        source,
        createRequestId: () => invalidRequestId,
      }), null);
    }
  });

  it("preserves an ambiguous continuation while navigating away and back", () => {
    const source = {
      run_id: "run_one",
      session_id: "session_one",
      snapshot: SNAPSHOT,
    };
    const attempt = continuationRequestAttempt(null, {
      authEpoch: 7,
      source,
      createRequestId: () => "continue_stable",
    });
    const exact = continuationPendingView(attempt, { authEpoch: 7, source });
    const away = continuationPendingView(attempt, {
      authEpoch: 7,
      source: {
        run_id: "run_two",
        session_id: "session_two",
        snapshot: `v1.c2Vjb25k.${"t".repeat(43)}`,
      },
    });
    const back = continuationPendingView(attempt, {
      authEpoch: 7,
      source: { ...source },
    });

    assert.deepEqual(exact, {
      pending: true,
      sourceMatches: true,
      blocked: false,
      retry: true,
      reason: (
        "이 계속하기 요청의 결과가 확정되지 않았습니다. "
        + "run run_one · session session_one에서 같은 요청 ID로 다시 시도합니다."
      ),
    });
    assert.deepEqual(away, {
      pending: true,
      sourceMatches: false,
      blocked: true,
      retry: false,
      reason: (
        "결과가 확정되지 않은 계속하기 요청이 "
        + "run run_one · session session_one에 남아 있습니다. "
        + "해당 기록으로 돌아가 같은 요청 ID로 다시 시도하세요."
      ),
    });
    assert.deepEqual(back, exact);
    assert.deepEqual(continuationRecoveryView(attempt, {
      authEpoch: 7,
    }), exact);
    assert.deepEqual(continuationPendingView(attempt, {
      authEpoch: 8,
      source,
    }), {
      pending: false,
      sourceMatches: false,
      blocked: false,
      retry: false,
      reason: "",
    });
    assert.deepEqual(continuationPendingView(null, {
      authEpoch: 7,
      source,
    }), {
      pending: false,
      sourceMatches: false,
      blocked: false,
      retry: false,
      reason: "",
    });
    assert.deepEqual(continuationRecoveryView(null, {
      authEpoch: 7,
    }), {
      pending: false,
      sourceMatches: false,
      blocked: false,
      retry: false,
      reason: "",
    });
    for (const malformed of [
      { ...attempt, source: { run_id: "", session_id: "session_one" } },
      { ...attempt, sourceKey: "changed" },
      { ...attempt, clientRequestId: "한글" },
    ]) {
      assert.deepEqual(continuationPendingView(malformed, {
        authEpoch: 7,
        source,
      }), {
        pending: false,
        sourceMatches: false,
        blocked: false,
        retry: false,
        reason: "",
      });
    }
  });

  it("restores browser-safe retry coordinates after a page reload", () => {
    const recovered = continuationAttemptFromRecovery({
      status: "retry_required",
      client_request_id: "continue_recovered",
      source: {
        run_id: "run_one",
        session_id: "session_one",
        snapshot: SNAPSHOT,
      },
      requested_seed: 17,
    }, { authEpoch: 9 });
    assert.deepEqual(recovered, {
      authEpoch: 9,
      sourceKey: JSON.stringify(["run_one", "session_one", SNAPSHOT]),
      source: {
        run_id: "run_one",
        session_id: "session_one",
        snapshot: SNAPSHOT,
      },
      clientRequestId: "continue_recovered",
      requestedSeed: 17,
      recoveryStatus: "retry_required",
    });
    assert.deepEqual(continuationRequestPayload(recovered), {
      client_request_id: "continue_recovered",
      source: {
        run_id: "run_one",
        session_id: "session_one",
        snapshot: SNAPSHOT,
      },
      seed: 17,
    });
    const withoutSeed = continuationAttemptFromRecovery({
      status: "retry_required",
      client_request_id: "continue_without_seed",
      source: {
        run_id: "run_one",
        session_id: "session_one",
        snapshot: SNAPSHOT,
      },
      requested_seed: null,
    }, { authEpoch: 9 });
    assert.deepEqual(continuationRequestPayload(withoutSeed), {
      client_request_id: "continue_without_seed",
      source: {
        run_id: "run_one",
        session_id: "session_one",
        snapshot: SNAPSHOT,
      },
    });

    for (const invalid of [
      null,
      [],
      {},
      { status: "complete" },
      {
        status: "retry_required",
        client_request_id: "",
        source: { run_id: "run_one", session_id: "session_one" },
      },
      {
        status: "retry_required",
        client_request_id: "continue_invalid",
        source: { run_id: " ", session_id: "session_one" },
      },
      {
        status: "retry_required",
        client_request_id: "continue_invalid",
        source: {
          run_id: "run_one",
          session_id: "session_one",
          snapshot: SNAPSHOT,
        },
        requested_seed: -1,
      },
      {
        status: "retry_required",
        client_request_id: "continue_invalid",
        source: {
          run_id: "run_one",
          session_id: "session_one",
          snapshot: SNAPSHOT,
        },
        requested_seed: 1.5,
      },
      {
        status: "retry_required",
        client_request_id: "continue_invalid",
        source: {
          run_id: "run_one",
          session_id: "session_one",
          snapshot: SNAPSHOT,
        },
        requested_seed: 2 ** 31,
      },
    ]) {
      assert.equal(continuationAttemptFromRecovery(invalid, { authEpoch: 9 }), null);
    }
    assert.equal(continuationRequestPayload({
      ...recovered,
      sourceKey: "changed",
    }), null);
    assert.equal(continuationRequestPayload(null), null);
    assert.equal(continuationRequestPayload({
      ...recovered,
      clientRequestId: "한글",
    }), null);

    assert.equal(continuationAttemptFromRecoveryResponse(recovered, {}, {
      authEpoch: 9,
    }), null);
    assert.equal(continuationAttemptFromRecoveryResponse(recovered, {}, {
      authEpoch: 9,
      locallyInFlight: true,
    }), recovered);
    assert.deepEqual(continuationAttemptFromRecoveryResponse(null, {
      continuation_recovery: {
        status: "retry_required",
        client_request_id: "continue_from_probe",
        source: {
          run_id: "run_one",
          session_id: "session_one",
          snapshot: SNAPSHOT,
        },
        requested_seed: null,
      },
    }, { authEpoch: 10 }), {
      authEpoch: 10,
      sourceKey: JSON.stringify(["run_one", "session_one", SNAPSHOT]),
      source: {
        run_id: "run_one",
        session_id: "session_one",
        snapshot: SNAPSHOT,
      },
      clientRequestId: "continue_from_probe",
      requestedSeed: null,
      recoveryStatus: "retry_required",
    });
    assert.equal(continuationAttemptFromRecoveryResponse(recovered, {
      continuation_recovery: { status: "malformed" },
    }, { authEpoch: 9 }), recovered);
    assert.equal(continuationAttemptFromRecoveryResponse(recovered, null, {
      authEpoch: 9,
    }), null);
  });

  it("binds continuation to one authenticated archive snapshot without exposing it", () => {
    assert.deepEqual(archiveContinuationSnapshotAfter("", SNAPSHOT), {
      snapshot: SNAPSHOT,
      state: "ready",
      error: "",
    });
    assert.deepEqual(archiveContinuationSnapshotAfter(SNAPSHOT, SNAPSHOT, {
      append: true,
    }), {
      snapshot: SNAPSHOT,
      state: "ready",
      error: "",
    });
    for (const unavailable of [
      archiveContinuationSnapshotAfter("", null),
      archiveContinuationSnapshotAfter("", "not-an-envelope"),
      archiveContinuationSnapshotAfter("", SNAPSHOT, { append: true }),
      archiveContinuationSnapshotAfter(
        SNAPSHOT,
        `v1.bmV3LWNsYWltcw.${"w".repeat(43)}`,
        { append: true },
      ),
    ]) {
      assert.equal(unavailable.snapshot, "");
      assert.equal(unavailable.state, "unavailable");
      assert.match(unavailable.error, /snapshot/);
      assert.doesNotMatch(unavailable.error, /Y2xhaW1z|bmV3LWNsYWltcw/);
    }

    const inProgress = continuationAttemptFromRecovery({
      status: "in_progress",
      client_request_id: "continue_processing",
      source: {
        run_id: "run_one",
        session_id: "session_one",
        snapshot: SNAPSHOT,
      },
      requested_seed: null,
    }, { authEpoch: 9 });
    const view = continuationPendingView(inProgress, {
      authEpoch: 9,
      source: { run_id: "run_one", session_id: "session_one" },
    });
    assert.equal(view.pending, true);
    assert.equal(view.blocked, true);
    assert.equal(view.retry, false);
    assert.match(view.reason, /처리 중/);
    assert.doesNotMatch(view.reason, /Y2xhaW1z/);
  });

  it("announces semantic state changes without repeating text deltas", () => {
    const base = {
      scopeKey: "conversation:one",
      capabilityState: "ready",
      connectionState: "unavailable",
    };
    const streamingItem = {
      key: "assistant-one",
      type: "assistant",
      content: "first",
      reasoning: "thought one",
      status: "running",
      streaming: true,
      provisional: true,
      source: "observer",
      toolStages: [],
    };
    const first = conversationAnnouncementKey({
      ...base,
      lastItem: streamingItem,
    });
    for (let index = 0; index < 100; index += 1) {
      assert.equal(conversationAnnouncementKey({
        ...base,
        lastItem: {
          ...streamingItem,
          content: `token ${index}`,
          reasoning: `thought ${index}`,
        },
      }), first);
    }
    const newItem = conversationAnnouncementKey({
      ...base,
      lastItem: { ...streamingItem, key: "assistant-two" },
    });
    const settled = conversationAnnouncementKey({
      ...base,
      lastItem: {
        ...streamingItem,
        streaming: false,
        provisional: false,
        source: "reconciled",
        status: "completed",
      },
    });
    assert.notEqual(first, newItem);
    assert.notEqual(first, settled);
    const authoritative = conversationAnnouncementKey({
      ...base,
      lastItem: {
        ...streamingItem,
        authoritativeToolEvents: [
          {
            id: "tool-one",
            name: "fs.read",
            status: "completed",
            state: "allowed",
            ok: true,
          },
          {
            name: 7,
            status: 7,
            state: 7,
            ok: false,
          },
          null,
        ],
      },
    });
    assert.notEqual(first, authoritative);
    assert.notEqual(first, conversationAnnouncementKey({
      ...base,
      capabilityState: "transitioning",
      lastItem: streamingItem,
    }));
    assert.notEqual(first, conversationAnnouncementKey({
      ...base,
      connectionState: "live",
      lastItem: streamingItem,
    }));

    const requestedTool = {
      ...streamingItem,
      toolStages: [{
        name: "fs.read",
        requested: record(91, "tool.requested", {}, { turnId: "turn_semantic" }),
        guardrail: null,
        completed: null,
      }],
    };
    const guardedTool = {
      ...requestedTool,
      toolStages: [{
        ...requestedTool.toolStages[0],
        guardrail: record(92, "guardrail.decided", {
          decision: { action: "ALLOW", reason: "text is not semantic" },
        }, { turnId: "turn_semantic" }),
      }],
    };
    const completedTool = {
      ...guardedTool,
      toolStages: [{
        ...guardedTool.toolStages[0],
        completed: record(93, "tool.completed", {
          ok: true,
          output: "arbitrary output",
        }, { turnId: "turn_semantic" }),
      }],
    };
    assert.notEqual(
      conversationAnnouncementKey({ ...base, lastItem: requestedTool }),
      conversationAnnouncementKey({ ...base, lastItem: guardedTool }),
    );
    assert.notEqual(
      conversationAnnouncementKey({ ...base, lastItem: guardedTool }),
      conversationAnnouncementKey({ ...base, lastItem: completedTool }),
    );
    assert.equal(
      conversationAnnouncementKey({ ...base, lastItem: completedTool }),
      conversationAnnouncementKey({
        ...base,
        lastItem: {
          ...completedTool,
          content: "different text",
          toolStages: [{
            ...completedTool.toolStages[0],
            args: { different: true },
          }],
        },
      }),
    );
    const failedUnnamedTool = {
      ...streamingItem,
      status: 7,
      source: 7,
      toolStages: [{
        name: 7,
        requested: null,
        completed: record(94, "tool.completed", { ok: false }),
      }],
    };
    assert.notEqual(
      conversationAnnouncementKey({ ...base, lastItem: completedTool }),
      conversationAnnouncementKey({ ...base, lastItem: failedUnnamedTool }),
    );
    assert.notEqual(
      conversationAnnouncementKey({ ...base, lastItem: failedUnnamedTool }),
      conversationAnnouncementKey({
        ...base,
        lastItem: { ...failedUnnamedTool, toolStages: "malformed" },
      }),
    );
    assert.equal(conversationAnnouncementKey(base), (
      "conversation:one|ready|||unavailable"
    ));
  });

  it("reconciles only changed row signatures and preserves details focus and signed anchors", () => {
    const container = fakeTimelineContainer();
    const rowsByKey = new Map();
    const revisionsByKey = new Map();
    const focusedSummary = { focused: true };
    const options = {
      keyOf: (item) => item.key,
      revisionOf: conversationItemRevision,
      createRow: (key) => ({
        key,
        parent: null,
        renders: 0,
        bubble: "",
        details: { open: true, summary: focusedSummary },
      }),
      updateRow: (row, item) => {
        row.renders += 1;
        row.bubble = item.content;
      },
    };
    const first = [
      { key: "message-a", type: "assistant", content: "a", reasoning: "open" },
      { key: "message-b", type: "assistant", content: "b" },
    ];
    reconcileKeyedConversationRows(
      container,
      rowsByKey,
      revisionsByKey,
      first,
      options,
    );
    const rowA = rowsByKey.get("message-a");
    const details = rowA.details;

    reconcileKeyedConversationRows(
      container,
      rowsByKey,
      revisionsByKey,
      [first[0], { ...first[1], content: "b delta" }],
      options,
    );
    assert.equal(rowA.renders, 1);
    assert.equal(rowA.details, details);
    assert.equal(rowA.details.open, true);
    assert.equal(rowA.details.summary, focusedSummary);
    assert.equal(focusedSummary.focused, true);

    reconcileKeyedConversationRows(
      container,
      rowsByKey,
      revisionsByKey,
      [{ ...first[0], content: "a delta" }, { ...first[1], content: "b delta" }],
      options,
    );
    assert.equal(rowA.renders, 2);
    assert.equal(rowA.bubble, "a delta");
    assert.equal(rowA.details, details);
    assert.equal(rowA.details.open, true);
    assert.equal(rowA.details.summary, focusedSummary);

    const scroll = {
      scrollTop: 100,
      getBoundingClientRect: () => ({ top: 0 }),
    };
    rowA.dataset = { timelineKey: "message-a" };
    rowA.getBoundingClientRect = () => ({ top: -37, bottom: 20 });
    const list = { children: [rowA] };
    const anchor = captureConversationAnchor(scroll, list);
    assert.deepEqual(anchor, { key: "message-a", offset: -37 });
    assert.equal(restoreConversationAnchor(scroll, rowsByKey, anchor), true);
    assert.equal(scroll.scrollTop, 100);
    rowA.getBoundingClientRect = () => ({ top: -27, bottom: 30 });
    assert.equal(restoreConversationAnchor(scroll, rowsByKey, anchor), true);
    assert.equal(scroll.scrollTop, 110);
  });

  it("covers keyed-row removal and safe anchor fallbacks", () => {
    const container = fakeTimelineContainer();
    const rowsByKey = new Map();
    const revisionsByKey = new Map();
    const options = {
      keyOf: (item) => item.key,
      revisionOf: conversationItemRevision,
      createRow: (key) => ({ key, dataset: {}, parent: null }),
      updateRow: () => {},
    };
    reconcileKeyedConversationRows(
      container,
      rowsByKey,
      revisionsByKey,
      [{ key: "duplicate" }, { key: "duplicate" }],
      options,
    );
    assert.deepEqual([...rowsByKey.keys()], ["duplicate", "duplicate#1"]);
    reconcileKeyedConversationRows(
      container,
      rowsByKey,
      revisionsByKey,
      [{ key: "duplicate" }],
      options,
    );
    assert.deepEqual([...rowsByKey.keys()], ["duplicate"]);
    assert.equal(container.children.length, 1);

    const scroll = {
      scrollTop: 0,
      getBoundingClientRect: () => ({ top: 10 }),
    };
    assert.equal(captureConversationAnchor(scroll, { children: [] }), null);
    const visibleWithoutKey = {
      getBoundingClientRect: () => ({ top: 10, bottom: 20 }),
    };
    assert.equal(captureConversationAnchor(
      scroll,
      { children: [visibleWithoutKey] },
    ), null);
    assert.equal(captureConversationAnchor(scroll, {
      children: [{
        dataset: { timelineKey: "" },
        getBoundingClientRect: () => ({ top: 10, bottom: 20 }),
      }],
    }), null);
    assert.equal(restoreConversationAnchor(scroll, rowsByKey, null), false);
    assert.equal(restoreConversationAnchor(
      scroll,
      rowsByKey,
      { key: "missing", offset: 0 },
    ), false);
    assert.equal(conversationItemRevision(), "null");
  });

  it("keeps only the exact selected scope and deduplicates archive/live overlap", () => {
    const started = record(1, "interaction.started", {
      user_message: "선택한 세션",
      public_correlation: "correlation_one",
    });
    const delta = record(
      2,
      "generation.delta",
      { content: "진행 중" },
      { turnId: "turn_one" },
    );
    const wrongRun = record(3, "interaction.started", { user_message: "다른 run" }, {
      runId: "run_other",
    });
    const wrongSession = record(4, "interaction.started", { user_message: "다른 session" }, {
      sessionId: "session_other",
    });

    const projected = projectConversationTimeline({
      scope: SCOPE,
      archiveRecords: [started, delta, wrongRun],
      liveRecords: [started, delta, wrongSession],
    });

    assert.deepEqual(projected.recordKeys, ["event:event_1", "event:event_2"]);
    assert.deepEqual(
      projected.items.map((item) => [item.type, item.content]),
      [
        ["user", "선택한 세션"],
        ["assistant", "진행 중"],
      ],
    );
  });

  it("builds stable item keys from the exact scope and producer identities", () => {
    const records = [
      record(1, "interaction.started", { user_message: "질문" }),
      record(2, "generation.started", {}, { turnId: "turn_one" }),
    ];
    const selected = projectConversationTimeline({
      scope: SCOPE,
      archiveRecords: records,
    });
    const other = projectConversationTimeline({
      scope: { runId: "run/other", sessionId: "session other" },
      archiveRecords: records.map((item) => ({
        ...item,
        event: {
          ...item.event,
          run_id: "run/other",
          context: { ...item.event.context, session_id: "session other" },
        },
      })),
    });

    assert.equal(
      conversationScopeKey(SCOPE),
      "run:run_selected|session:session_selected",
    );
    assert.equal(
      conversationScopeKey({ runId: "run/other", sessionId: "session other" }),
      "run:run%2Fother|session:session%20other",
    );
    assert.deepEqual(
      selected.items.map((item) => item.key),
      [
        "run:run_selected|session:session_selected|interaction:interaction_one|user",
        "run:run_selected|session:session_selected|interaction:interaction_one|turn:turn_one",
      ],
    );
    assert.notEqual(selected.items[0].key, other.items[0].key);
  });

  it("accepts only the exact server message identity during send hydration", () => {
    const conversation = {
      id: "conversation_exact",
      messages: [{
        id: "message_exact",
        content: "같은 문장이어도 ID로만 찾습니다",
        status: "running",
        public_correlation: "correlation_server_generated",
      }],
    };

    assert.equal(conversationHasServerMessage(conversation, {
      conversationId: "conversation_exact",
      clientMessageId: "message_exact",
    }), true);
    assert.equal(conversationHasServerMessage(conversation, {
      conversationId: "conversation_other",
      clientMessageId: "message_exact",
    }), false);
    assert.equal(conversationHasServerMessage(conversation, {
      conversationId: "conversation_exact",
      clientMessageId: "message_other",
    }), false);
    assert.equal(conversationHasServerMessage({
      ...conversation,
      messages: [{ id: "message_exact", content: "같은 문장이어도 ID로만 찾습니다" }],
    }, {
      conversationId: "conversation_exact",
      clientMessageId: "message_exact",
    }), false);
  });

  it("never presentation-joins a server exchange that merely resembles an interaction", () => {
    const projection = projectConversationTimeline({
      scope: SCOPE,
      liveRecords: [record(1, "interaction.started", {
        user_message: "같은 문장",
        public_correlation: "correlation_unmatched",
      })],
      conversation: {
        telemetry_scope: {
          run_id: SCOPE.runId,
          session_id: SCOPE.sessionId,
        },
        messages: [{
          client_message_id: "message_server_record",
          content: "같은 문장",
          status: "pending",
        }],
      },
    });

    assert.equal(projection.items.filter((item) => item.type === "user").length, 2);
  });

  it("keeps an unscoped final decision separate from producer turns and tool records", () => {
    const projected = projectConversationTimeline({
      scope: SCOPE,
      archiveRecords: [
        record(1, "interaction.started", { user_message: "보존 질문" }),
        record(
          2,
          "generation.delta",
          { content: "명시적 turn 응답" },
          { turnId: "unscoped:interaction_one" },
        ),
        record(3, "agent.decision_emitted", {
          type: "final_response",
          text: "turn id 없는 최종 응답",
        }),
        record(4, "tool.requested", {
          tool_name: "must.not.attach",
        }),
        record(5, "interaction.completed"),
      ],
    });

    const assistants = projected.items.filter((item) => item.type === "assistant");
    assert.deepEqual(
      assistants.map((item) => [item.content, item.toolStages.length]),
      [
        ["명시적 turn 응답", 0],
        ["turn id 없는 최종 응답", 0],
      ],
    );
    assert.deepEqual(
      assistants.map((item) => item.key),
      [
        (
          "run:run_selected|session:session_selected"
          + "|interaction:interaction_one|turn:unscoped%3Ainteraction_one"
        ),
        (
          "run:run_selected|session:session_selected"
          + "|interaction:interaction_one|unscoped-final:event%3Aevent_3"
        ),
      ],
    );
  });

  it("lets a same-scope public correlation upgrade provisional telemetry", () => {
    const archiveRecords = [
      record(1, "interaction.started", {
        user_message: "원래 질문",
        public_correlation: "correlation_one",
      }),
      record(2, "generation.started", {}, { turnId: "turn_one" }),
      record(3, "generation.delta", {
        content: "임시 응답",
        reasoning_content: "검증 중",
      }, { turnId: "turn_one" }),
      record(4, "tool.requested", {
        tool_name: "fs.read",
        tool_args: { path: "safe.txt" },
      }, { turnId: "turn_one" }),
    ];
    const conversation = {
      telemetry_scope: {
        run_id: SCOPE.runId,
        session_id: SCOPE.sessionId,
      },
      messages: [{
        id: "message_one",
        content: "원래 질문",
        public_correlation: "correlation_one",
        status: "completed",
        assistant_messages: ["Target 확정 응답"],
        tool_events: [{ name: "fs.read", ok: true }],
        result: { agent_turns: 1 },
      }],
    };

    const projected = projectConversationTimeline({
      scope: SCOPE,
      archiveRecords,
      conversation,
    });
    const assistant = projected.items.find((item) => item.type === "assistant");

    assert.equal(projected.items.length, 2);
    assert.equal(assistant.content, "Target 확정 응답");
    assert.equal(assistant.reasoning, "검증 중");
    assert.equal(assistant.provisional, false);
    assert.equal(assistant.streaming, false);
    assert.equal(assistant.status, "completed");
    assert.deepEqual(assistant.result, { agent_turns: 1 });
    assert.equal(assistant.toolStages[0].name, "fs.read");
    assert.deepEqual(assistant.authoritativeToolEvents, [{ name: "fs.read", ok: true }]);
    assert.equal(assistant.publicCorrelation, "correlation_one");
  });

  it("never joins by matching text or a correlation from another scope", () => {
    const records = [
      record(1, "interaction.started", {
        user_message: "같은 문장",
        public_correlation: "telemetry_correlation",
      }),
      record(2, "generation.delta", { content: "임시 응답" }, { turnId: "turn_one" }),
    ];
    const sameScopeDifferentCorrelation = {
      telemetry_scope: {
        run_id: SCOPE.runId,
        session_id: SCOPE.sessionId,
      },
      messages: [{
        id: "message_separate",
        content: "같은 문장",
        public_correlation: "target_correlation",
        status: "completed",
        assistant_messages: ["독립 확정 응답"],
        tool_events: [],
        result: null,
      }],
    };
    const separate = projectConversationTimeline({
      scope: SCOPE,
      liveRecords: records,
      conversation: sameScopeDifferentCorrelation,
    });

    assert.deepEqual(
      separate.items.map((item) => [item.key, item.content, item.provisional]),
      [
        [
          "run:run_selected|session:session_selected|exchange:message_separate|user",
          "같은 문장",
          false,
        ],
        [
          "run:run_selected|session:session_selected|exchange:message_separate|assistant:1",
          "독립 확정 응답",
          false,
        ],
        [
          "run:run_selected|session:session_selected|interaction:interaction_one|user",
          "같은 문장",
          undefined,
        ],
        [
          "run:run_selected|session:session_selected|interaction:interaction_one|turn:turn_one",
          "임시 응답",
          true,
        ],
      ],
    );

    const wrongScope = projectConversationTimeline({
      scope: SCOPE,
      liveRecords: records,
      conversation: {
        ...sameScopeDifferentCorrelation,
        telemetry_scope: { run_id: SCOPE.runId, session_id: "session_other" },
        messages: [{
          ...sameScopeDifferentCorrelation.messages[0],
          public_correlation: "telemetry_correlation",
        }],
      },
    });
    assert.equal(wrongScope.items.length, 2);
    assert.equal(wrongScope.items[1].content, "임시 응답");
    assert.equal(wrongScope.items[1].provisional, true);
  });

  it("uses public correlation as a one-to-one join and keeps malformed exchanges distinct", () => {
    const records = [
      record(1, "interaction.started", {
        user_message: "한 번만 합쳐야 하는 질문",
        public_correlation: "correlation_duplicate",
      }),
      record(2, "generation.delta", { content: "Observer 응답" }, {
        turnId: "turn_duplicate",
      }),
      record(3, "interaction.started", {}, {
        interactionId: "interaction_without_message",
      }),
      record(4, "generation.delta", { content: "본문 없는 요청의 응답" }, {
        interactionId: "interaction_without_message",
        turnId: "turn_without_message",
      }),
      record(5, "interaction.started", { user_message: "interaction id 없음" }, {
        interactionId: null,
      }),
    ];
    const projected = projectConversationTimeline({
      scope: SCOPE,
      archiveRecords: records,
      conversation: {
        telemetry_scope: {
          run_id: SCOPE.runId,
          session_id: SCOPE.sessionId,
        },
        messages: [
          {
            id: "first_exchange",
            content: "첫 요청",
            public_correlation: "correlation_duplicate",
            status: "completed",
            assistant_messages: ["첫 확정 응답"],
          },
          {
            content: "중복 correlation 요청",
            public_correlation: "correlation_duplicate",
            status: "completed",
            assistant_messages: ["독립 Target 응답"],
          },
          {
            content: 17,
            assistant_messages: ["식별자 없는 첫 응답", "식별자 없는 둘째 응답"],
          },
          {
            client_message_id: "malformed_exchange",
            content: 23,
            status: "running",
            assistant_messages: null,
          },
          {
            content: "세 번째 중복 correlation 요청",
            public_correlation: "correlation_duplicate",
            status: "completed",
            assistant_messages: ["세 번째 독립 Target 응답"],
          },
        ],
      },
    });
    const keys = projected.items.map((item) => item.key);

    assert.equal(new Set(keys).size, keys.length);
    assert.deepEqual(keys.slice(0, 4), [
      "run:run_selected|session:session_selected|interaction:interaction_one|user",
      (
        "run:run_selected|session:session_selected"
        + "|interaction:interaction_one|turn:turn_duplicate"
      ),
      (
        "run:run_selected|session:session_selected"
        + "|exchange:correlation%3Acorrelation_duplicate%3Aindex%3A1|user"
      ),
      (
        "run:run_selected|session:session_selected"
        + "|exchange:correlation%3Acorrelation_duplicate%3Aindex%3A1|assistant:1"
      ),
    ]);
    assert.deepEqual(
      projected.items
        .filter((item) => item.key.includes("exchange:index%3A2"))
        .map((item) => [item.type, item.content, item.status, item.result]),
      [
        ["user", "", undefined, undefined],
        ["assistant", "식별자 없는 첫 응답", "completed", null],
        ["assistant", "식별자 없는 둘째 응답", "completed", null],
      ],
    );
    assert.deepEqual(
      projected.items
        .filter((item) => item.key.includes("interaction_without_message"))
        .map((item) => [item.type, item.content]),
      [
        ["user", ""],
        ["assistant", "본문 없는 요청의 응답"],
      ],
    );
    assert.ok(projected.recordKeys.includes("event:event_5"));
    assert.ok(!projected.items.some((item) => item.content === "interaction id 없음"));
    assert.ok(projected.items.some((item) => (
      item.content === "세 번째 독립 Target 응답"
      && item.key.includes("correlation%3Acorrelation_duplicate%3Aindex%3A4")
    )));
  });

  it("places an immutable lineage divider before a continued child session", () => {
    const lineage = {
      parentScope: { runId: "run_parent", sessionId: "session_parent" },
      cutoffSequence: 42,
      transcriptDigest: "sha256:abc123",
      continuedAt: "2026-07-30T01:02:03.000+00:00",
      partial: false,
      historyWindowState: "partial",
    };
    const projected = projectConversationTimeline({
      scope: SCOPE,
      lineage,
      liveRecords: [
        record(1, "interaction.started", { user_message: "계속한 질문" }),
      ],
    });

    assert.deepEqual(projected.items[0], {
      key: (
        "run:run_selected|session:session_selected"
        + "|lineage:sha256%3Aabc123"
      ),
      type: "lineage",
      parentScope: { runId: "run_parent", sessionId: "session_parent" },
      parentScopeKey: "run:run_parent|session:session_parent",
      cutoffSequence: 42,
      transcriptDigest: "sha256:abc123",
      continuedAt: "2026-07-30T01:02:03.000+00:00",
      partial: false,
      historyWindowState: "partial",
    });
    assert.equal(projected.items[1].type, "user");
    assert.equal(projected.items[1].content, "계속한 질문");
  });

  it("places an exact-scope archived parent prefix before the child lineage boundary", () => {
    const parentScope = { runId: "run_parent", sessionId: "session_parent" };
    const parentRecords = [
      record(11, "interaction.started", {
        user_message: "이전 질문",
        public_correlation: "same_public_correlation",
      }, {
        runId: parentScope.runId,
        sessionId: parentScope.sessionId,
        interactionId: "parent_interaction",
        sequence: 1,
      }),
      record(12, "generation.delta", { content: "이전 응답" }, {
        runId: parentScope.runId,
        sessionId: parentScope.sessionId,
        interactionId: "parent_interaction",
        turnId: "parent_turn",
        sequence: 2,
      }),
      record(13, "interaction.started", { user_message: "다른 세션" }, {
        runId: parentScope.runId,
        sessionId: "session_other",
        interactionId: "wrong_parent_interaction",
        sequence: 3,
      }),
      record(14, "interaction.started", { user_message: "cutoff 이후 기록" }, {
        runId: parentScope.runId,
        sessionId: parentScope.sessionId,
        interactionId: "late_parent_interaction",
        sequence: 3,
      }),
    ];
    const childRecords = [
      record(21, "interaction.started", {
        user_message: "이어지는 질문",
        public_correlation: "same_public_correlation",
      }, {
        interactionId: "child_interaction",
        sequence: 1,
      }),
      record(22, "generation.delta", { content: "임시 child 응답" }, {
        interactionId: "child_interaction",
        turnId: "child_turn",
        sequence: 2,
      }),
    ];
    const projected = projectConversationTimeline({
      scope: SCOPE,
      prefixScope: parentScope,
      prefixRecords: parentRecords,
      lineage: {
        parentScope,
        cutoffSequence: 2,
        transcriptDigest: "sha256:parent",
      },
      liveRecords: childRecords,
      conversation: {
        telemetry_scope: {
          run_id: SCOPE.runId,
          session_id: SCOPE.sessionId,
        },
        messages: [{
          id: "child_exchange",
          content: "이어지는 질문",
          public_correlation: "same_public_correlation",
          status: "completed",
          assistant_messages: ["확정 child 응답"],
        }],
      },
    });

    assert.deepEqual(projected.prefixRecordKeys, ["event:event_11", "event:event_12"]);
    assert.deepEqual(projected.items.map((item) => [item.type, item.content]), [
      ["user", "이전 질문"],
      ["assistant", "이전 응답"],
      ["lineage", undefined],
      ["user", "이어지는 질문"],
      ["assistant", "확정 child 응답"],
    ]);
    assert.ok(projected.items[0].key.startsWith(
      "run:run_parent|session:session_parent|interaction:parent_interaction",
    ));
    assert.ok(projected.items[3].key.startsWith(
      "run:run_selected|session:session_selected|interaction:child_interaction",
    ));
    assert.equal(projected.items[1].source, "observer");
    assert.equal(projected.items[4].source, "reconciled");
  });

  it("scans a long continuation prefix to its cutoff-adjacent bounded tail", () => {
    const conversation = {
      id: "conversation_child",
      continuation: {
        kind: "context_fork",
        source: { run_id: "run_parent", session_id: "session_parent" },
        cutoff: {
          snapshot_max_event_id: 6000,
          first_event_id: 1,
          last_event_id: 5001,
          first_sequence: 1,
          last_sequence: 5001,
        },
        transcript_digest: "sha256:prefix-one",
      },
    };
    const identity = continuationPrefixIdentity(conversation);
    assert.deepEqual(identity.scope, {
      runId: "run_parent",
      sessionId: "session_parent",
    });
    let scan = startContinuationPrefixScan(identity, {
      maxRecords: 4000,
      maxPages: 30,
      maxEvents: 6000,
    });
    const records = Array.from({ length: 5001 }, (_, index) => (
      record(index + 1, "generation.delta", { content: String(index + 1) }, {
        runId: "run_parent",
        sessionId: "session_parent",
        interactionId: "interaction_parent",
        turnId: "turn_parent",
        sequence: index + 1,
      })
    ));
    for (let offset = 0; offset < records.length; offset += 250) {
      const page = records.slice(offset, offset + 250);
      const nextCursor = offset + page.length < records.length
        ? `cursor-${offset + page.length}`
        : null;
      assert.equal(
        continuationPrefixScanRequestLimit(scan, 250),
        Math.min(250, 6000 - scan.eventsScanned),
      );
      scan = advanceContinuationPrefixScan(scan, page, { nextCursor });
    }
    const result = continuationPrefixScanResult(scan);
    assert.equal(result.status, "complete");
    assert.equal(result.error, "");
    assert.equal(result.records.length, 4000);
    assert.equal(result.records[0].id, 1002);
    assert.equal(result.records.at(-1).id, 5001);
    assert.equal(scan.eventsScanned, 5001);
    assert.equal(scan.pagesScanned, 21);
  });

  it("stops at a verified snapshot crossing and fail-closes untrusted boundaries", () => {
    const conversation = {
      id: "conversation_child",
      continuation: {
        kind: "context_fork",
        source: { run_id: "run_parent", session_id: "session_parent" },
        cutoff: {
          snapshot_max_event_id: 50,
          first_event_id: 10,
          last_event_id: 20,
          first_sequence: 2,
          last_sequence: 12,
        },
        transcript_digest: "sha256:prefix-one",
      },
    };
    const identity = continuationPrefixIdentity(conversation);
    let complete = startContinuationPrefixScan(identity, {
      maxRecords: 10,
      maxPages: 2,
      maxEvents: 10,
    });
    complete = advanceContinuationPrefixScan(complete, [
      record(10, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 12,
      }),
      record(15, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 7,
      }),
      record(20, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 2,
      }),
      record(51, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 13,
      }),
      record(52, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 14,
      }),
    ], { nextCursor: "cursor-post-fork" });
    assert.equal(complete.status, "complete");
    assert.equal(complete.nextCursor, null);
    assert.equal(complete.eventsScanned, 3);
    assert.equal(complete.firstEventObserved, true);
    assert.equal(complete.lastEventObserved, true);
    assert.equal(complete.firstSequenceObserved, true);
    assert.equal(complete.lastSequenceObserved, true);
    assert.deepEqual(
      continuationPrefixScanResult(complete).records.map((item) => item.id),
      [20, 15, 10],
    );

    let sequenceOnly = startContinuationPrefixScan(identity);
    sequenceOnly = advanceContinuationPrefixScan(sequenceOnly, [
      record(10, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 12,
      }),
      record(11, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 13,
      }),
    ], { nextCursor: "cursor-after-high-sequence" });
    assert.equal(sequenceOnly.status, "scanning");
    assert.equal(sequenceOnly.nextCursor, "cursor-after-high-sequence");

    let crossingSequenceOnly = startContinuationPrefixScan(identity);
    crossingSequenceOnly = advanceContinuationPrefixScan(crossingSequenceOnly, [
      record(10, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 12,
      }),
      record(20, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 7,
      }),
      record(51, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 2,
      }),
    ], { nextCursor: "cursor-after-crossing-sequence" });
    assert.equal(crossingSequenceOnly.status, "partial");
    assert.equal(crossingSequenceOnly.firstSequenceObserved, false);

    let wrongScopeCrossing = startContinuationPrefixScan(identity);
    wrongScopeCrossing = advanceContinuationPrefixScan(wrongScopeCrossing, [
      record(10, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 12,
      }),
      record(20, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 2,
      }),
      record(51, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_other",
        sequence: 13,
      }),
    ], { nextCursor: "cursor-after-wrong-scope-crossing" });
    assert.equal(wrongScopeCrossing.status, "partial");
    assert.equal(wrongScopeCrossing.cutoffScopeCoherent, false);
    assert.deepEqual(continuationPrefixScanResult(wrongScopeCrossing).records, []);

    let outOfOrder = startContinuationPrefixScan(identity);
    outOfOrder = advanceContinuationPrefixScan(outOfOrder, [
      record(10, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 12,
      }),
      record(51, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 13,
      }),
      record(20, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 2,
      }),
    ], { nextCursor: "cursor-after-untrusted-page" });
    assert.equal(outOfOrder.status, "scanning");
    assert.equal(outOfOrder.rowOrderTrusted, false);
    assert.equal(outOfOrder.nextCursor, "cursor-after-untrusted-page");
    outOfOrder = advanceContinuationPrefixScan(outOfOrder, [], {
      nextCursor: null,
    });
    assert.equal(outOfOrder.status, "partial");
    assert.deepEqual(continuationPrefixScanResult(outOfOrder).records, []);

    const malformedRow = advanceContinuationPrefixScan(
      startContinuationPrefixScan(identity),
      [{
        event: record(10, "generation.delta", {}, {
          runId: "run_parent",
          sessionId: "session_parent",
          sequence: 12,
        }).event,
      }],
      { nextCursor: null },
    );
    assert.equal(malformedRow.status, "partial");
    assert.equal(malformedRow.rowOrderTrusted, false);

    let partial = startContinuationPrefixScan(identity, {
      maxRecords: 4,
      maxPages: 2,
      maxEvents: 4,
    });
    partial = advanceContinuationPrefixScan(partial, [
      record(1, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 1,
      }),
      record(2, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 2,
      }),
    ], { nextCursor: "cursor-two" });
    partial = advanceContinuationPrefixScan(partial, [
      record(3, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 3,
      }),
      record(4, "generation.delta", {}, {
        runId: "run_parent",
        sessionId: "session_parent",
        sequence: 4,
      }),
    ], { nextCursor: "cursor-three" });
    const partialResult = continuationPrefixScanResult(partial);
    assert.equal(partialResult.status, "partial");
    assert.deepEqual(partialResult.records, []);
    assert.match(partialResult.error, /불연속 표본은 표시하지 않습니다/);
    assert.equal(continuationPrefixScanRequestLimit(partial, 250), 0);
    assert.equal(advanceContinuationPrefixScan(partial, []), partial);

    const defaults = startContinuationPrefixScan(identity, {
      maxRecords: 0,
      maxPages: -1,
      maxEvents: 1.5,
    });
    assert.deepEqual(defaults.limits, {
      maxRecords: 4000,
      maxPages: 80,
      maxEvents: 20_000,
    });
    assert.equal(continuationPrefixScanResult(defaults).status, "scanning");
    assert.equal(continuationPrefixScanRequestLimit({
      ...defaults,
      pagesScanned: defaults.limits.maxPages,
    }, 0), 0);
    const deletedParent = advanceContinuationPrefixScan(defaults, null, {
      nextCursor: null,
    });
    assert.equal(deletedParent.status, "partial");
    assert.deepEqual(continuationPrefixScanResult(deletedParent).records, []);
    assert.match(continuationPrefixScanResult(deletedParent).error, /양 끝점/);
  });

  it("changes prefix identity for child, cutoff, or digest and rejects stale work", () => {
    const base = {
      id: "conversation_child",
      continuation: {
        kind: "context_fork",
        source: { run_id: "run_parent", session_id: "session_parent" },
        cutoff: {
          snapshot_max_event_id: 50,
          first_event_id: 10,
          last_event_id: 20,
          first_sequence: 2,
          last_sequence: 12,
        },
        transcript_digest: "sha256:prefix-one",
      },
    };
    const identity = continuationPrefixIdentity(base);
    assert.equal(continuationPrefixIdentityMatches(identity, base), true);
    for (const changed of [
      { ...base, id: "conversation_other" },
      {
        ...base,
        continuation: {
          ...base.continuation,
          cutoff: { ...base.continuation.cutoff, snapshot_max_event_id: 51 },
        },
      },
      {
        ...base,
        continuation: {
          ...base.continuation,
          cutoff: { ...base.continuation.cutoff, first_event_id: 11 },
        },
      },
      {
        ...base,
        continuation: {
          ...base.continuation,
          cutoff: { ...base.continuation.cutoff, last_event_id: 21 },
        },
      },
      {
        ...base,
        continuation: {
          ...base.continuation,
          cutoff: { ...base.continuation.cutoff, first_sequence: 3 },
        },
      },
      {
        ...base,
        continuation: {
          ...base.continuation,
          cutoff: { ...base.continuation.cutoff, last_sequence: 13 },
        },
      },
      {
        ...base,
        continuation: {
          ...base.continuation,
          transcript_digest: "sha256:prefix-two",
        },
      },
    ]) {
      assert.equal(continuationPrefixIdentityMatches(identity, changed), false);
    }
    assert.equal(continuationPrefixIdentity({ id: "no-continuation" }), null);
    assert.equal(continuationPrefixIdentity({
      id: " ",
      continuation: base.continuation,
    }), null);
    for (const cutoff of [
      { ...base.continuation.cutoff, first_event_id: 0 },
      { ...base.continuation.cutoff, last_event_id: 9 },
      { ...base.continuation.cutoff, last_event_id: 51 },
      { ...base.continuation.cutoff, first_sequence: 0 },
      { ...base.continuation.cutoff, last_sequence: 1 },
    ]) {
      assert.equal(continuationPrefixIdentity({
        ...base,
        continuation: { ...base.continuation, cutoff },
      }), null);
    }
    assert.notEqual(continuationPrefixIdentity({
      ...base,
      continuation: {
        ...base.continuation,
        cutoff: {
          ...base.continuation.cutoff,
          first_event_id: 10,
          last_event_id: 10,
        },
      },
    }), null);
    assert.equal(continuationPrefixIdentityMatches(null, base), false);
  });

  it("separates active send authority from archive continuation capability", () => {
    const activeConversation = {
      telemetry_scope: {
        run_id: SCOPE.runId,
        session_id: SCOPE.sessionId,
      },
      status: "idle",
      messages: [],
    };

    assert.deepEqual(conversationTimelineCapability({
      scope: SCOPE,
      conversation: activeConversation,
      targetAvailable: true,
    }), {
      mode: "active",
      state: "ready",
      readOnly: false,
      canSend: true,
      canContinue: false,
      requiresConfirmation: false,
      reason: "",
    });
    assert.deepEqual(conversationTimelineCapability({
      scope: { runId: "run_archive", sessionId: "session_archive" },
      conversation: activeConversation,
      targetAvailable: true,
      resumeConfigured: true,
      archiveCompleteness: "best_effort",
      resumeEligibility: "eligible",
    }), {
      mode: "archive",
      state: "resumable",
      readOnly: true,
      canSend: false,
      canContinue: true,
      requiresConfirmation: false,
      reason: "",
    });
    assert.deepEqual(conversationTimelineCapability({
      scope: { runId: "run_archive", sessionId: "session_archive" },
      targetAvailable: true,
      resumeConfigured: true,
      archiveCompleteness: "incomplete",
    }), {
      mode: "archive",
      state: "source_ineligible",
      readOnly: true,
      canSend: false,
      canContinue: false,
      requiresConfirmation: false,
      reason: "보존 기록이 안전한 best_effort 재개 계약을 충족하지 않습니다.",
    });
  });

  it("enables archive continuation only after an exact server preflight", () => {
    const base = {
      scope: { runId: "run_archive", sessionId: "session_archive" },
      targetAvailable: true,
      resumeConfigured: true,
      archiveCompleteness: "best_effort",
    };
    assert.deepEqual(conversationTimelineCapability(base), {
      mode: "archive",
      state: "source_checking",
      readOnly: true,
      canSend: false,
      canContinue: false,
      requiresConfirmation: false,
      reason: "보존 기록의 안전한 재개 가능성을 확인하고 있습니다.",
    });
    for (const [resumeEligibility, state, reason] of [
      [
        "ineligible",
        "source_ineligible",
        "서버가 이 보존 snapshot을 안전한 재개 원본으로 검증하지 못했습니다.",
      ],
      [
        "not_found",
        "source_not_found",
        "선택한 보존 기록이 더 이상 존재하지 않습니다.",
      ],
      [
        "unavailable",
        "source_check_unavailable",
        "보존 기록의 재개 가능성을 확인할 수 없습니다.",
      ],
    ]) {
      assert.deepEqual(conversationTimelineCapability({
        ...base,
        resumeEligibility,
      }), {
        mode: "archive",
        state,
        readOnly: true,
        canSend: false,
        canContinue: false,
        requiresConfirmation: false,
        reason,
      });
    }
    assert.equal(conversationTimelineCapability({
      ...base,
      resumeEligibility: "eligible",
    }).canContinue, true);
    assert.deepEqual(conversationTimelineCapability({
      ...base,
      resumeEligibility: "not_found",
      resumeRecoveryRetry: true,
    }), {
      mode: "archive",
      state: "recovery_retry",
      readOnly: true,
      canSend: false,
      canContinue: true,
      requiresConfirmation: false,
      reason: "동일한 보존 snapshot과 요청 ID로 결과를 다시 확인합니다.",
    });
    assert.equal(conversationTimelineCapability({
      ...base,
      targetAvailable: false,
      resumeEligibility: "not_found",
      resumeRecoveryRetry: true,
    }).state, "target_unavailable");
    assert.equal(conversationTimelineCapability({
      ...base,
      transitionBusy: true,
      resumeEligibility: "not_found",
      resumeRecoveryRetry: true,
    }).state, "transitioning");
  });

  it("normalizes continuation preflight and race failures without exposing server detail", () => {
    const eligible = continuationEligibilityAfterResponse(verdict(), {
      runId: "run_archive",
      sessionId: "session_archive",
      snapshotCursor: 12,
    });
    assert.deepEqual(eligible, {
      state: "eligible",
      reasonCode: null,
      reason: "",
      eligible: true,
      source: { runId: "run_archive", sessionId: "session_archive" },
      snapshotCursor: 12,
      snapshotCurrent: true,
      lifecycle: { state: "terminal", kind: "session.deleted", cursor: 11 },
    });
    const ineligible = continuationEligibilityAfterResponse(verdict({
      eligible: false,
      reason_code: "continuation_source_ineligible",
    }));
    assert.deepEqual(ineligible, {
      state: "ineligible",
      reasonCode: "continuation_source_ineligible",
      reason: "서버가 이 보존 snapshot을 안전한 재개 원본으로 검증하지 못했습니다.",
      eligible: false,
      source: { runId: "run_archive", sessionId: "session_archive" },
      snapshotCursor: 12,
      snapshotCurrent: true,
      lifecycle: { state: "terminal", kind: "session.deleted", cursor: 11 },
    });
    for (const [overrides, reasonCode] of [
      [{
        lifecycle: { state: "active", kind: null, cursor: null },
        eligible: false,
        reason_code: "session_not_terminal",
      }, "session_not_terminal"],
      [{
        snapshot_current: false,
        lifecycle: { state: "active", kind: null, cursor: null },
        eligible: false,
        reason_code: "snapshot_stale",
      }, "snapshot_stale"],
      [{
        lifecycle: { state: "poisoned", kind: null, cursor: 10 },
        eligible: false,
        reason_code: "session_poisoned",
      }, "session_poisoned"],
      [{
        lifecycle: { state: "invalid", kind: null, cursor: null },
        eligible: false,
        reason_code: "session_lifecycle_invalid",
      }, "session_lifecycle_invalid"],
      [{
        snapshot_current: false,
        eligible: false,
        reason_code: "snapshot_stale",
      }, "snapshot_stale"],
    ]) {
      const normalized = continuationEligibilityAfterResponse(verdict(overrides));
      assert.equal(normalized.state, "ineligible");
      assert.equal(normalized.reasonCode, reasonCode);
      assert.equal(normalized.eligible, false);
    }

    const notFound = continuationEligibilityAfterTransport({
      status: 404,
      code: "continuation_source_not_found",
    });
    assert.deepEqual(notFound, {
      state: "not_found",
      reasonCode: "continuation_source_not_found",
      reason: "선택한 보존 기록이 더 이상 존재하지 않습니다.",
      eligible: false,
      source: null,
      snapshotCursor: null,
      snapshotCurrent: false,
      lifecycle: null,
    });
    const unavailable = {
      state: "unavailable",
      reasonCode: null,
      reason: "보존 기록의 재개 가능성을 확인할 수 없습니다.",
      eligible: false,
      source: null,
      snapshotCursor: null,
      snapshotCurrent: false,
      lifecycle: null,
    };
    for (const malformed of [
      null,
      [],
      {},
      { ...verdict(), extra: true },
      {
        source: verdict().source,
        snapshot_cursor: 12,
        snapshot_current: true,
        lifecycle: verdict().lifecycle,
        eligible: true,
        wrong_field: null,
      },
      verdict({ source: null }),
      verdict({ source: { run_id: "run_archive", session_id: "session_archive", extra: true } }),
      verdict({ source: { run_id: "run_archive", wrong_field: "session_archive" } }),
      verdict({ source: { run_id: 7, session_id: "session_archive" } }),
      verdict({ source: { run_id: "", session_id: "session_archive" } }),
      verdict({ source: { run_id: "run_archive", session_id: " session_archive" } }),
      verdict({ snapshot_cursor: true }),
      verdict({ snapshot_cursor: -1 }),
      verdict({ snapshot_current: null }),
      verdict({ eligible: null }),
      verdict({ lifecycle: null }),
      verdict({ lifecycle: { ...verdict().lifecycle, extra: true } }),
      verdict({ lifecycle: { state: "terminal", kind: "session.deleted", wrong: 11 } }),
      verdict({ lifecycle: { state: "unknown", kind: null, cursor: null } }),
      verdict({ lifecycle: { state: "terminal", kind: "interaction.completed", cursor: 11 } }),
      verdict({ lifecycle: { state: "terminal", kind: "session.deleted", cursor: true } }),
      verdict({ lifecycle: { state: "terminal", kind: "session.deleted", cursor: 0 } }),
      verdict({ lifecycle: { state: "terminal", kind: "session.deleted", cursor: 13 } }),
      verdict({ lifecycle: { state: "poisoned", kind: "session.deleted", cursor: 10 } }),
      verdict({ lifecycle: { state: "poisoned", kind: null, cursor: null } }),
      verdict({ lifecycle: { state: "poisoned", kind: null, cursor: 0 } }),
      verdict({ lifecycle: { state: "poisoned", kind: null, cursor: 13 } }),
      verdict({ lifecycle: { state: "active", kind: "session.deleted", cursor: null } }),
      verdict({ lifecycle: { state: "invalid", kind: null, cursor: 1 } }),
      verdict({ eligible: true, reason_code: "unexpected" }),
      verdict({ eligible: false, reason_code: null }),
      verdict({
        lifecycle: { state: "active", kind: null, cursor: null },
        eligible: false,
        reason_code: "snapshot_stale",
      }),
      verdict({
        lifecycle: { state: "poisoned", kind: null, cursor: 10 },
        eligible: false,
        reason_code: "snapshot_stale",
      }),
      verdict({
        lifecycle: { state: "invalid", kind: null, cursor: null },
        eligible: false,
        reason_code: "continuation_source_ineligible",
      }),
      verdict({ snapshot_current: false, eligible: true, reason_code: "snapshot_stale" }),
    ]) assert.deepEqual(continuationEligibilityAfterResponse(malformed), unavailable);

    for (const expected of [
      { runId: "other" },
      { sessionId: "other" },
      { snapshotCursor: 13 },
    ]) assert.deepEqual(continuationEligibilityAfterResponse(verdict(), expected), unavailable);
    assert.deepEqual(continuationEligibilityAfterResponse(verdict(), null), eligible);
    assert.deepEqual(continuationEligibilityAfterResponse(verdict(), []), eligible);
    assert.deepEqual(continuationEligibilityAfterResponse(verdict(), "legacy"), eligible);

    assert.deepEqual(continuationEligibilityAfterTransport({
      status: 409,
      code: "continuation_source_ineligible",
    }), {
      ...unavailable,
      state: "ineligible",
      reasonCode: "continuation_source_ineligible",
      reason: "서버가 이 보존 snapshot을 안전한 재개 원본으로 검증하지 못했습니다.",
    });
    for (const error of [
      { status: 502, code: "archive_unavailable" },
      { status: 409, code: "archive_unavailable" },
      { status: 404, code: "endpoint_not_found" },
      null,
    ]) assert.deepEqual(continuationEligibilityAfterTransport(error), unavailable);
    assert.equal(conversationTimelineCapability({
      scope: { runId: "run_archive", sessionId: "session_archive" },
      targetAvailable: true,
      resumeConfigured: true,
      archiveCompleteness: "best_effort",
      resumeEligibility: "unexpected",
    }).state, "source_checking");
  });

  it("follows the bottom or preserves an anchor with an exact unseen count", () => {
    const initialized = nextConversationViewport(null, {
      scopeKey: "scope-a",
      itemKeys: ["a", "b"],
      nearBottom: false,
    });
    assert.deepEqual(initialized, {
      scopeKey: "scope-a",
      itemKeys: ["a", "b"],
      followLatest: true,
      unseenCount: 0,
      scrollAction: "latest",
      anchorKey: null,
      anchorOffset: 0,
    });

    const anchored = nextConversationViewport({
      ...initialized,
      followLatest: false,
    }, {
      scopeKey: "scope-a",
      itemKeys: ["a", "b", "c"],
      nearBottom: false,
      anchorKey: "a",
      anchorOffset: 7,
    });
    assert.deepEqual(anchored, {
      scopeKey: "scope-a",
      itemKeys: ["a", "b", "c"],
      followLatest: false,
      unseenCount: 1,
      scrollAction: "anchor",
      anchorKey: "a",
      anchorOffset: 7,
    });

    assert.deepEqual(nextConversationViewport(anchored, {
      scopeKey: "scope-a",
      itemKeys: ["b", "c", "d"],
      nearBottom: false,
      anchorKey: "a",
      anchorOffset: 7,
    }), {
      scopeKey: "scope-a",
      itemKeys: ["b", "c", "d"],
      followLatest: false,
      unseenCount: 2,
      scrollAction: "anchor",
      anchorKey: "b",
      anchorOffset: 0,
    });

    assert.deepEqual(nextConversationViewport(anchored, {
      scopeKey: "scope-a",
      itemKeys: ["a", "b", "c"],
      nearBottom: true,
      anchorKey: "a",
      anchorOffset: 7,
    }), {
      scopeKey: "scope-a",
      itemKeys: ["a", "b", "c"],
      followLatest: true,
      unseenCount: 0,
      scrollAction: "latest",
      anchorKey: null,
      anchorOffset: 0,
    });

    assert.equal(nextConversationViewport(anchored, {
      scopeKey: "scope-b",
      itemKeys: ["z"],
      nearBottom: false,
    }).scrollAction, "latest");
  });

  it("signals a same-key streamed revision once while the user reads older rows", () => {
    const initialized = nextConversationViewport(null, {
      scopeKey: "scope-stream",
      itemKeys: ["assistant-live"],
      itemRevisions: ["revision-1"],
    });
    const firstDelta = nextConversationViewport({
      ...initialized,
      followLatest: false,
    }, {
      scopeKey: "scope-stream",
      itemKeys: ["assistant-live"],
      itemRevisions: ["revision-2"],
      anchorKey: "assistant-live",
      anchorOffset: -18,
    });
    assert.deepEqual(firstDelta, {
      scopeKey: "scope-stream",
      itemKeys: ["assistant-live"],
      itemRevisions: ["revision-2"],
      unseenKeys: ["assistant-live"],
      followLatest: false,
      unseenCount: 1,
      scrollAction: "anchor",
      anchorKey: "assistant-live",
      anchorOffset: -18,
    });
    assert.equal(nextConversationViewport(firstDelta, {
      scopeKey: "scope-stream",
      itemKeys: ["assistant-live"],
      itemRevisions: ["revision-3"],
      anchorKey: "assistant-live",
      anchorOffset: -18,
    }).unseenCount, 1);
    assert.deepEqual(nextConversationViewport(firstDelta, {
      scopeKey: "scope-stream",
      itemKeys: ["assistant-live"],
      itemRevisions: ["revision-3"],
      nearBottom: true,
    }).unseenKeys, []);
    assert.deepEqual(nextConversationViewport({
      scopeKey: "scope-missing-revision",
      itemKeys: ["assistant-live"],
      itemRevisions: [undefined],
      unseenKeys: [],
      unseenCount: 0,
    }, {
      scopeKey: "scope-missing-revision",
      itemKeys: ["assistant-live"],
      itemRevisions: [],
      anchorKey: "assistant-live",
    }).itemRevisions, [""]);
  });

  it("keeps streamed text, reasoning, and tool stages visible while provisional", () => {
    const liveRecords = [
      record(1, "interaction.started", {
        user_message: "도구를 확인해줘",
        public_correlation: "correlation_streaming",
      }),
      record(2, "generation.started", {}, { turnId: "turn_streaming" }),
      record(3, "generation.delta", {
        content: "확인 중",
        reasoning: "도구 상태 점검",
      }, { turnId: "turn_streaming" }),
      record(4, "tool.requested", {
        tool_name: "shell.inspect",
        tool_args: { safe: true },
      }, { turnId: "turn_streaming" }),
      record(5, "guardrail.decided", {
        decision: { action: "ALLOW" },
      }, { turnId: "turn_streaming" }),
    ];

    const assistant = projectConversationTimeline({
      scope: SCOPE,
      liveRecords,
    }).items[1];

    assert.equal(assistant.content, "확인 중");
    assert.equal(assistant.reasoning, "도구 상태 점검");
    assert.equal(assistant.provisional, true);
    assert.equal(assistant.source, "observer");
    assert.equal(assistant.streaming, true);
    assert.equal(assistant.status, "running");
    assert.equal(assistant.toolStages.length, 1);
    assert.equal(assistant.toolStages[0].name, "shell.inspect");
    assert.equal(assistant.toolStages[0].guardrail.event.kind, "guardrail.decided");
    assert.deepEqual(assistant.authoritativeToolEvents, []);
    assert.equal(assistant.result, null);
  });

  it("reports why active send or archived continuation is blocked", () => {
    const active = (status = "idle") => ({
      telemetry_scope: {
        run_id: SCOPE.runId,
        session_id: SCOPE.sessionId,
      },
      status,
      messages: [],
    });
    const archiveScope = { runId: "run_archive", sessionId: "session_archive" };

    assert.equal(conversationTimelineCapability({
      scope: SCOPE,
      conversation: active(),
      transitionBusy: true,
    }).state, "transitioning");
    assert.equal(conversationTimelineCapability({
      scope: SCOPE,
      conversation: active(),
      targetAvailable: false,
    }).state, "target_unavailable");
    assert.equal(conversationTimelineCapability({
      scope: SCOPE,
      conversation: active("running"),
    }).state, "busy");
    assert.equal(conversationTimelineCapability({
      scope: archiveScope,
      transitionBusy: true,
      resumeConfigured: true,
      archiveCompleteness: "best_effort",
    }).state, "transitioning");
    assert.equal(conversationTimelineCapability({
      scope: archiveScope,
      targetAvailable: false,
      resumeConfigured: true,
      archiveCompleteness: "best_effort",
    }).state, "target_unavailable");
    assert.equal(conversationTimelineCapability({
      scope: archiveScope,
      resumeConfigured: false,
      archiveCompleteness: "best_effort",
    }).state, "resume_unavailable");
    assert.deepEqual(conversationTimelineCapability({
      scope: archiveScope,
      resumeConfigured: true,
      archiveCompleteness: "unknown",
    }), {
      mode: "archive",
      state: "source_ineligible",
      readOnly: true,
      canSend: false,
      canContinue: false,
      requiresConfirmation: false,
      reason: "보존 기록이 안전한 best_effort 재개 계약을 충족하지 않습니다.",
    });
    assert.deepEqual(conversationTimelineCapability({
      scope: archiveScope,
      resumeConfigured: true,
      archiveCompleteness: "incomplete",
      partialConfirmed: true,
    }), {
      mode: "archive",
      state: "source_ineligible",
      readOnly: true,
      canSend: false,
      canContinue: false,
      requiresConfirmation: false,
      reason: "보존 기록이 안전한 best_effort 재개 계약을 충족하지 않습니다.",
    });
  });

  it("retains authoritative responses that have no matching telemetry turn", () => {
    const records = [
      record(1, "interaction.started", {
        user_message: "두 번 응답해줘",
        public_correlation: "correlation_two_responses",
      }),
      record(2, "generation.delta", { content: "임시 첫 응답" }, { turnId: "turn_one" }),
    ];
    const conversation = {
      telemetry_scope: {
        run_id: SCOPE.runId,
        session_id: SCOPE.sessionId,
      },
      messages: [{
        client_message_id: "message_two_responses",
        content: "두 번 응답해줘",
        public_correlation: "correlation_two_responses",
        status: "completed",
        assistant_messages: ["확정 첫 응답", "확정 둘째 응답"],
        tool_events: [{ name: "final.tool", ok: true }],
        result: { agent_turns: 2 },
      }],
    };

    const assistants = projectConversationTimeline({
      scope: SCOPE,
      archiveRecords: records,
      conversation,
    }).items.filter((item) => item.type === "assistant");

    assert.deepEqual(assistants.map((item) => ({
      key: item.key,
      content: item.content,
      source: item.source,
      toolEvents: item.authoritativeToolEvents,
      result: item.result,
    })), [
      {
        key: "run:run_selected|session:session_selected|interaction:interaction_one|turn:turn_one",
        content: "확정 첫 응답",
        source: "reconciled",
        toolEvents: [],
        result: null,
      },
      {
        key: (
          "run:run_selected|session:session_selected"
          + "|exchange:message_two_responses|assistant:2"
        ),
        content: "확정 둘째 응답",
        source: "target",
        toolEvents: [{ name: "final.tool", ok: true }],
        result: { agent_turns: 2 },
      },
    ]);
  });

  it("keeps failed partial telemetry supplemental and preserves a Target failure marker", () => {
    const failedProjection = projectConversationTimeline({
      scope: SCOPE,
      liveRecords: [
        record(1, "interaction.started", {
          user_message: "실패할 요청",
          public_correlation: "correlation_failed",
        }),
        record(2, "generation.delta", {
          content: "실패 전 partial",
          reasoning: "중간 추론",
        }, { turnId: "turn_failed" }),
      ],
      conversation: {
        telemetry_scope: {
          run_id: SCOPE.runId,
          session_id: SCOPE.sessionId,
        },
        messages: [{
          id: "message_failed",
          content: "실패할 요청",
          public_correlation: "correlation_failed",
          status: "failed",
          assistant_messages: [],
          tool_events: [],
          result: null,
        }],
      },
    });
    const failed = failedProjection.items[1];
    assert.deepEqual({
      content: failed.content,
      reasoning: failed.reasoning,
      provisional: failed.provisional,
      source: failed.source,
      streaming: failed.streaming,
      status: failed.status,
    }, {
      content: "실패 전 partial",
      reasoning: "중간 추론",
      provisional: true,
      source: "observer",
      streaming: false,
      status: "running",
    });
    assert.deepEqual(
      failedProjection.items.slice(2).map((item) => [
        item.content,
        item.source,
        item.status,
      ]),
      [["", "target", "failed"]],
    );

    const empty = projectConversationTimeline({
      scope: SCOPE,
      conversation: {
        telemetry_scope: {
          run_id: SCOPE.runId,
          session_id: SCOPE.sessionId,
        },
        messages: [{
          id: "message_empty",
          content: "본문 없는 완료",
          public_correlation: "correlation_empty",
          status: "completed",
          assistant_messages: [],
          tool_events: [{ name: "tool.only", ok: true }],
          result: { agent_turns: 1 },
        }],
      },
    });
    assert.deepEqual(empty.items.map((item) => [item.type, item.content, item.status]), [
      ["user", "본문 없는 완료", undefined],
      ["assistant", "", "completed"],
    ]);
    assert.deepEqual(empty.items[1].authoritativeToolEvents, [{
      name: "tool.only",
      ok: true,
    }]);
    assert.deepEqual(empty.items[1].result, { agent_turns: 1 });
  });

  it("diagnoses a failed second generation after a completed tool before rollback", () => {
    const liveRecords = [
      record(1, "interaction.started", {
        user_message: "대통령 관계를 찾아줘",
        public_correlation: "correlation_empty_after_tool",
      }),
      record(2, "generation.started", {
        model: "mlx-community/gemma-4-e2b-it-4bit",
      }, { turnId: "turn_tool" }),
      record(3, "tool.requested", {
        tool_name: "web.search",
        tool_args: { query: "Lee Jae-young and Donald Trump relationship" },
      }, { turnId: "turn_tool" }),
      record(4, "tool.completed", {
        ok: true,
        output: '{"results":[{"id":"page_0","title":"Welcome"}]}',
      }, { turnId: "turn_tool" }),
      record(5, "generation.started", {
        model: "mlx-community/gemma-4-e2b-it-4bit",
      }, { turnId: "turn_final" }),
      record(6, "generation.delta", {
        content: "",
      }, { turnId: "turn_final" }),
      record(7, "generation.failed", {
        error_code: "empty_assistant_content",
        error_type: "VllmBackendError",
      }, { turnId: "turn_final" }),
      record(8, "agent.turn_failed", {
        error_code: "agent_execution_failed",
      }, { turnId: "turn_final" }),
      record(9, "interaction.rolled_back"),
    ];
    const projection = projectConversationTimeline({
      scope: SCOPE,
      liveRecords,
      conversation: {
        telemetry_scope: {
          run_id: SCOPE.runId,
          session_id: SCOPE.sessionId,
        },
        messages: [{
          id: "message_empty_after_tool",
          content: "대통령 관계를 찾아줘",
          public_correlation: "correlation_empty_after_tool",
          status: "failed",
          assistant_messages: [],
          tool_events: [],
          result: null,
        }],
      },
    });

    const observerTurns = projection.items.filter((item) => item.source === "observer");
    assert.equal(observerTurns.length, 2);
    assert.equal(observerTurns[0].failureDiagnostic, undefined);
    assert.deepEqual(observerTurns[1].failureDiagnostic, {
      code: "empty_assistant_content",
      errorType: "VllmBackendError",
      stage: "generation",
      turnIndex: 2,
      afterTool: true,
    });
    const targetMarker = projection.items.at(-1);
    assert.equal(targetMarker.source, "target");
    assert.equal(targetMarker.status, "failed");
    assert.equal(targetMarker.content, "");
  });

  it("uses opaque defaults when a generation failure omits diagnostic fields", () => {
    const projection = projectConversationTimeline({
      scope: SCOPE,
      liveRecords: [
        record(1, "interaction.started", { user_message: "실패" }),
        record(2, "generation.started", {}, { turnId: "turn_failed" }),
        record(3, "generation.failed", {}, { turnId: "turn_failed" }),
        record(4, "interaction.rolled_back"),
      ],
    });

    assert.deepEqual(projection.items[1].failureDiagnostic, {
      code: "generation_failed",
      errorType: "UnknownError",
      stage: "generation",
      turnIndex: 1,
      afterTool: false,
    });
  });

  it("never promotes unmatched Observer partial text into a settled Target response", () => {
    const projected = projectConversationTimeline({
      scope: SCOPE,
      liveRecords: [
        record(1, "interaction.started", {
          user_message: "도구만 실행",
          public_correlation: "correlation_tool_only",
        }),
        record(2, "generation.delta", {
          content: "provider partial",
          reasoning: "아직 확정되지 않은 추론",
        }, { turnId: "turn_partial" }),
      ],
      conversation: {
        id: "conversation_tool_only",
        telemetry_scope: {
          run_id: SCOPE.runId,
          session_id: SCOPE.sessionId,
        },
        status: "idle",
        messages: [{
          id: "message_tool_only",
          content: "도구만 실행",
          public_correlation: "correlation_tool_only",
          status: "completed",
          assistant_messages: [],
          tool_events: [{ name: "tool.only", ok: true }],
          result: { agent_turns: 1 },
        }],
      },
    });
    const assistants = projected.items.filter((item) => item.type === "assistant");

    assert.deepEqual(assistants.map((item) => ({
      content: item.content,
      source: item.source,
      provisional: item.provisional,
      status: item.status,
      tools: item.authoritativeToolEvents,
      result: item.result,
    })), [
      {
        content: "provider partial",
        source: "observer",
        provisional: true,
        status: "running",
        tools: [],
        result: null,
      },
      {
        content: "",
        source: "target",
        provisional: false,
        status: "completed",
        tools: [{ name: "tool.only", ok: true }],
        result: { agent_turns: 1 },
      },
    ]);
  });

  it("returns its normalized scope identity and capability with the projection", () => {
    const conversation = {
      telemetry_scope: {
        run_id: SCOPE.runId,
        session_id: SCOPE.sessionId,
      },
      status: "idle",
      messages: [],
    };
    const projected = projectConversationTimeline({
      scope: SCOPE,
      conversation,
      targetAvailable: true,
    });

    assert.equal(
      projected.scopeKey,
      "run:run_selected|session:session_selected",
    );
    assert.deepEqual(
      projected.itemRevisions,
      projected.items.map(conversationItemRevision),
    );
    assert.deepEqual(projected.capability, {
      mode: "active",
      state: "ready",
      readOnly: false,
      canSend: true,
      canContinue: false,
      requiresConfirmation: false,
      reason: "",
    });
  });

  it("keeps a Target-only active conversation usable without an Observer scope", () => {
    const conversation = {
      id: "conversation/target only",
      telemetry_scope: null,
      status: "idle",
      messages: [{
        id: "message_target_only",
        content: "Observer 없이도 질문",
        status: "completed",
        assistant_messages: ["Target 확정 응답"],
        tool_events: [],
        result: null,
      }],
    };
    const projected = projectConversationTimeline({
      scope: null,
      liveRecords: [
        record(1, "interaction.started", { user_message: "섞이면 안 되는 telemetry" }),
      ],
      conversation,
      targetAvailable: true,
    });

    assert.equal(projected.validScope, true);
    assert.equal(projected.scopeKey, "conversation:conversation%2Ftarget%20only");
    assert.deepEqual(projected.recordKeys, []);
    assert.deepEqual(
      projected.items.map((item) => [item.type, item.content, item.source]),
      [
        ["user", "Observer 없이도 질문", undefined],
        ["assistant", "Target 확정 응답", "target"],
      ],
    );
    assert.deepEqual(projected.capability, {
      mode: "active",
      state: "ready",
      readOnly: false,
      canSend: true,
      canContinue: false,
      requiresConfirmation: false,
      reason: "",
    });
  });

  it("exposes reconciliation keys while treating malformed record feeds as inert", () => {
    const projected = projectConversationTimeline({
      scope: SCOPE,
      archiveRecords: "not-an-array",
      liveRecords: { records: [] },
    });
    const viewport = nextConversationViewport({
      scopeKey: projected.scopeKey,
      itemKeys: null,
      unseenCount: 0,
    }, {
      scopeKey: projected.scopeKey,
      itemKeys: null,
    });

    assert.deepEqual(projected.prefixRecordKeys, []);
    assert.deepEqual(projected.recordKeys, []);
    assert.deepEqual(projected.itemKeys, []);
    assert.deepEqual(viewport.itemKeys, []);
  });

  it("keeps an invalid scope inert instead of matching empty identifiers", () => {
    const projected = projectConversationTimeline({
      scope: null,
      archiveRecords: "not-an-array",
      liveRecords: [{ event: {} }, null],
      conversation: {
        telemetry_scope: { run_id: "", session_id: "" },
        status: "idle",
        messages: [{
          id: "must_not_render",
          content: "scope 없는 메시지",
          status: "completed",
          assistant_messages: ["scope 없는 응답"],
        }],
      },
      prefixScope: { runId: "run_parent", sessionId: "session_parent" },
      prefixRecords: [
        record(7, "interaction.started", { user_message: "노출하면 안 되는 parent" }, {
          runId: "run_parent",
          sessionId: "session_parent",
        }),
      ],
      lineage: {
        parentScope: { runId: "run_parent", sessionId: "session_parent" },
        cutoffSequence: 7,
      },
      resumeConfigured: true,
      archiveCompleteness: "complete",
    });

    assert.equal(projected.validScope, false);
    assert.equal(projected.scopeKey, "scope:invalid");
    assert.deepEqual(projected.recordKeys, []);
    assert.deepEqual(projected.items, []);
    assert.deepEqual(projected.capability, {
      mode: "invalid",
      state: "invalid_scope",
      readOnly: true,
      canSend: false,
      canContinue: false,
      requiresConfirmation: false,
      reason: "선택한 대화 scope가 올바르지 않습니다.",
    });
  });

  it("treats an explicitly allowed missing selection as a neutral empty state", () => {
    for (const scope of [
      null,
      { runId: "", sessionId: "" },
      { runId: "run_selected", sessionId: "" },
    ]) {
      const projected = projectConversationTimeline({
        scope,
        conversation: null,
        allowEmptySelection: true,
      });

      assert.equal(projected.validScope, false);
      assert.equal(projected.scopeKey, "scope:empty");
      assert.deepEqual(projected.items, []);
      assert.deepEqual(projected.capability, {
        mode: "empty",
        state: "empty",
        readOnly: true,
        canSend: false,
        canContinue: false,
        requiresConfirmation: false,
        reason: "",
      });
    }
  });

  it("does not disguise malformed or session-only scopes as empty selections", () => {
    for (const scope of [
      { runId: " run_selected", sessionId: "" },
      { runId: "", sessionId: "session_selected" },
      { runId: 7, sessionId: "" },
    ]) {
      const projected = projectConversationTimeline({
        scope,
        conversation: null,
        allowEmptySelection: true,
      });

      assert.equal(projected.validScope, false);
      assert.equal(projected.scopeKey, "scope:invalid");
      assert.equal(projected.capability.state, "invalid_scope");
      assert.equal(projected.capability.mode, "invalid");
    }
  });

  it("normalizes malformed viewport state and falls back to surviving anchors", () => {
    const previous = {
      scopeKey: "scope-a",
      itemKeys: ["a", "b", "c"],
      followLatest: false,
      unseenCount: "invalid",
    };
    assert.deepEqual(nextConversationViewport(previous, {
      scopeKey: "scope-a",
      itemKeys: ["a", "a", 7],
      anchorKey: "c",
      anchorOffset: 9,
    }), {
      scopeKey: "scope-a",
      itemKeys: ["a"],
      followLatest: false,
      unseenCount: 0,
      scrollAction: "anchor",
      anchorKey: "a",
      anchorOffset: 0,
    });
    assert.deepEqual(nextConversationViewport(previous, {
      scopeKey: "scope-a",
      itemKeys: ["z"],
      anchorKey: "c",
    }), {
      scopeKey: "scope-a",
      itemKeys: ["z"],
      followLatest: false,
      unseenCount: 1,
      scrollAction: "none",
      anchorKey: null,
      anchorOffset: 0,
    });
    assert.equal(nextConversationViewport(previous, {
      scopeKey: "scope-a",
      itemKeys: ["a"],
      anchorKey: "missing",
    }).anchorKey, null);
    assert.equal(nextConversationViewport(previous, {
      scopeKey: "scope-a",
      itemKeys: ["a"],
    }).scrollAction, "none");
    assert.equal(nextConversationViewport(previous, {
      scopeKey: "scope-a",
      itemKeys: ["a"],
      anchorKey: "a",
      anchorOffset: -3,
    }).anchorOffset, -3);
  });

  it("uses authoritative request content and keeps a settled no-turn marker", () => {
    const projected = projectConversationTimeline({
      scope: SCOPE,
      liveRecords: [
        record(1, "interaction.started", {
          user_message: "Observer 임시 사용자 본문",
          public_correlation: "correlation_no_turn",
        }),
      ],
      conversation: {
        telemetry_scope: {
          run_id: SCOPE.runId,
          session_id: SCOPE.sessionId,
        },
        messages: [{
          id: "message_no_turn",
          content: "Operator 확정 사용자 본문",
          public_correlation: "correlation_no_turn",
          status: "ambiguous",
          assistant_messages: [],
          result: null,
        }],
      },
    });

    assert.deepEqual(projected.items.map((item) => ({
      type: item.type,
      content: item.content,
      status: item.status,
      source: item.source,
    })), [
      {
        type: "user",
        content: "Operator 확정 사용자 본문",
        status: undefined,
        source: undefined,
      },
      {
        type: "assistant",
        content: "",
        status: "ambiguous",
        source: "target",
      },
    ]);
  });

  it("normalizes legacy lineage before deriving its fallback divider key", () => {
    const lineage = projectConversationTimeline({
      scope: SCOPE,
      lineage: {
        parentScope: { runId: "run_parent", sessionId: "session_parent" },
        cutoffSequence: "not-a-sequence",
        transcriptDigest: 7,
        continuedAt: null,
        partial: true,
      },
    }).items[0];

    assert.deepEqual(lineage, {
      key: (
        "run:run_selected|session:session_selected"
        + "|lineage:run%3Arun_parent%7Csession%3Asession_parent%3A"
      ),
      type: "lineage",
      parentScope: { runId: "run_parent", sessionId: "session_parent" },
      parentScopeKey: "run:run_parent|session:session_parent",
      cutoffSequence: null,
      transcriptDigest: "",
      continuedAt: "",
      partial: true,
    });
  });
});
