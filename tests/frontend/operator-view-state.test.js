import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  archiveSurfaceTransition,
  conversationEmptyStateView,
  createArchiveCatalogPoller,
  createSessionDiscoveryState,
  detailDrawerTransition,
  handoffDrawerAutoOpen,
  refreshCatalogSelection,
  sessionDiscoveryTransition,
} from "../../lab/operator/static/operator-view-state.js";

function createFakeTimers() {
  let nextId = 1;
  const pending = new Map();
  return {
    setTimeoutFn(callback, delay) {
      const id = nextId;
      nextId += 1;
      pending.set(id, { callback, delay });
      return id;
    },
    clearTimeoutFn(id) {
      pending.delete(id);
    },
    delays() {
      return [...pending.values()].map(({ delay }) => delay);
    },
    ids() {
      return [...pending.keys()];
    },
    async fireNext() {
      const entry = pending.entries().next().value;
      assert.ok(entry, "a scheduled timer is required");
      const [id, task] = entry;
      pending.delete(id);
      return task.callback();
    },
  };
}

const catalogSessionKey = (item) => item?.session_id || "";

describe("Operator view-only state", () => {
  it("baselines the first successful session catalog and marks only later poll discoveries", () => {
    let discovery = sessionDiscoveryTransition(createSessionDiscoveryState(), {
      type: "select-run",
      runId: "run_one",
    });

    // A failed request never dispatches a catalog-success action. If the first
    // success is a poll, it is still the baseline rather than a notification.
    discovery = sessionDiscoveryTransition(discovery, {
      type: "sessions-loaded",
      runId: "run_one",
      sessionIds: ["session_two", "session_one"],
      polling: true,
    });
    assert.deepEqual(discovery, {
      runId: "run_one",
      baselineReady: true,
      seenIds: ["session_two", "session_one"],
      unseenIds: [],
    });

    discovery = sessionDiscoveryTransition(discovery, {
      type: "sessions-loaded",
      runId: "run_one",
      sessionIds: ["session_three", "session_two", "session_one"],
      polling: true,
    });
    assert.deepEqual(discovery.unseenIds, ["session_three"]);
    assert.equal(discovery.unseenIds.includes("session_three"), true);
    assert.equal(discovery.unseenIds.includes("session_two"), false);

    // Pagination is user-requested catalog expansion, not a new observation.
    discovery = sessionDiscoveryTransition(discovery, {
      type: "sessions-loaded",
      runId: "run_one",
      sessionIds: ["session_zero"],
      polling: false,
    });
    assert.deepEqual(discovery.unseenIds, ["session_three"]);
    assert.equal(discovery.seenIds.includes("session_zero"), true);

    // Metadata-only polling of known IDs must not create duplicate notices.
    discovery = sessionDiscoveryTransition(discovery, {
      type: "sessions-loaded",
      runId: "run_one",
      sessionIds: ["session_three", "session_two"],
      polling: true,
    });
    assert.deepEqual(discovery.unseenIds, ["session_three"]);
  });

  it("acknowledges only a direct session selection and resets on run or auth scope changes", () => {
    let discovery = sessionDiscoveryTransition(createSessionDiscoveryState(), {
      type: "select-run",
      runId: "run_one",
    });
    discovery = sessionDiscoveryTransition(discovery, {
      type: "sessions-loaded",
      runId: "run_one",
      sessionIds: ["session_one"],
      polling: false,
    });
    discovery = sessionDiscoveryTransition(discovery, {
      type: "sessions-loaded",
      runId: "run_one",
      sessionIds: ["session_two", "session_one"],
      polling: true,
    });

    const programmatic = sessionDiscoveryTransition(discovery, {
      type: "acknowledge",
      runId: "run_one",
      sessionId: "session_two",
      direct: false,
    });
    assert.deepEqual(programmatic, discovery);
    const wrongScope = sessionDiscoveryTransition(discovery, {
      type: "acknowledge",
      runId: "run_other",
      sessionId: "session_two",
      direct: true,
    });
    assert.deepEqual(wrongScope, discovery);

    discovery = sessionDiscoveryTransition(discovery, {
      type: "acknowledge",
      runId: "run_one",
      sessionId: "session_two",
      direct: true,
    });
    assert.deepEqual(discovery.unseenIds, []);

    const sameRun = sessionDiscoveryTransition(discovery, {
      type: "select-run",
      runId: "run_one",
    });
    assert.deepEqual(sameRun, discovery);
    const nextRun = sessionDiscoveryTransition(discovery, {
      type: "select-run",
      runId: "run_two",
    });
    assert.deepEqual(nextRun, createSessionDiscoveryState("run_two"));
    assert.deepEqual(
      sessionDiscoveryTransition(discovery, { type: "reset" }),
      createSessionDiscoveryState(),
    );
  });

  it("bounds session discovery memory while retaining recent-first identities", () => {
    const sessionIds = Array.from({ length: 4005 }, (_, index) => `session_${index}`);
    let discovery = sessionDiscoveryTransition(createSessionDiscoveryState(), {
      type: "select-run",
      runId: "run_one",
    });
    discovery = sessionDiscoveryTransition(discovery, {
      type: "sessions-loaded",
      runId: "run_one",
      sessionIds: [],
      polling: false,
    });
    discovery = sessionDiscoveryTransition(discovery, {
      type: "sessions-loaded",
      runId: "run_one",
      sessionIds,
      polling: true,
    });

    assert.equal(discovery.seenIds.length, 4000);
    assert.equal(discovery.unseenIds.length, 4000);
    assert.deepEqual(discovery.seenIds.slice(0, 2), ["session_0", "session_1"]);
    assert.equal(discovery.seenIds.includes("session_4004"), false);
    assert.equal(discovery.runId === "run_other", false);
    assert.equal(discovery.unseenIds.includes(" session_0 "), false);
  });

  it("normalizes malformed discovery input and ignores stale or unknown actions", () => {
    const malformed = {
      runId: "run_one",
      baselineReady: "yes",
      seenIds: ["session_one", "session_one", " session_two ", 7],
      unseenIds: ["session_one", "session_missing", "session_one"],
    };
    const normalized = sessionDiscoveryTransition(malformed, { type: "unknown" });
    assert.deepEqual(normalized, {
      runId: "run_one",
      baselineReady: false,
      seenIds: ["session_one"],
      unseenIds: ["session_one"],
    });
    assert.deepEqual(
      sessionDiscoveryTransition(normalized, {
        type: "sessions-loaded",
        runId: "run_other",
        sessionIds: ["session_other"],
        polling: true,
      }),
      normalized,
    );
    assert.deepEqual(
      sessionDiscoveryTransition(normalized, {
        type: "acknowledge",
        runId: "run_one",
        sessionId: "",
        direct: true,
      }),
      normalized,
    );
    assert.deepEqual(sessionDiscoveryTransition(), createSessionDiscoveryState());
    assert.deepEqual(createSessionDiscoveryState(7), createSessionDiscoveryState());
    assert.deepEqual(sessionDiscoveryTransition({
      runId: "run_one",
      seenIds: null,
      unseenIds: null,
    }), createSessionDiscoveryState("run_one"));
  });

  it("refreshes selected catalog metadata without ever selecting a new item", () => {
    const incoming = [
      { session_id: "session_new", event_count: 1 },
      { session_id: "session_selected", event_count: 8 },
    ];

    assert.equal(refreshCatalogSelection(null, incoming, catalogSessionKey), null);
    assert.deepEqual(refreshCatalogSelection(
      { session_id: "session_selected", event_count: 2 },
      incoming,
      catalogSessionKey,
    ), { session_id: "session_selected", event_count: 8 });

    const absent = { session_id: "session_absent", event_count: 3 };
    assert.equal(refreshCatalogSelection(absent, incoming, catalogSessionKey), absent);
    assert.equal(refreshCatalogSelection(absent, null, catalogSessionKey), absent);
    assert.equal(
      refreshCatalogSelection({ event_count: 4 }, incoming, catalogSessionKey).event_count,
      4,
    );
    assert.equal(refreshCatalogSelection(undefined, incoming, catalogSessionKey), null);
  });

  it("polls every two seconds with one flight and only loads sessions for the selected run", async () => {
    const timers = createFakeTimers();
    let enabled = false;
    let selectedRun = null;
    const calls = [];
    const poller = createArchiveCatalogPoller({
      setTimeoutFn: timers.setTimeoutFn,
      clearTimeoutFn: timers.clearTimeoutFn,
      isEnabled: () => enabled,
      getSelectedRun: () => selectedRun,
      loadRuns: async () => calls.push("runs"),
      loadSessions: async (selection) => calls.push(["sessions", selection]),
      onError: (error) => assert.fail(error),
    });

    poller.start();
    assert.deepEqual(timers.delays(), []);
    enabled = true;
    poller.start();
    assert.deepEqual(timers.delays(), [2000]);

    await timers.fireNext();
    assert.deepEqual(calls, ["runs"]);
    assert.deepEqual(timers.delays(), [2000]);

    selectedRun = { runId: "run_one", epoch: 7 };
    await timers.fireNext();
    assert.deepEqual(calls, [
      "runs",
      "runs",
      ["sessions", { runId: "run_one", epoch: 7 }],
    ]);
    assert.deepEqual(timers.delays(), [2000]);

    poller.stop();
    assert.deepEqual(timers.delays(), []);
  });

  it("rejects overlapping polls and does not reschedule an in-flight poll after stop", async () => {
    const timers = createFakeTimers();
    let releaseRuns;
    const calls = [];
    const poller = createArchiveCatalogPoller({
      setTimeoutFn: timers.setTimeoutFn,
      clearTimeoutFn: timers.clearTimeoutFn,
      isEnabled: () => true,
      getSelectedRun: () => ({ runId: "run_one", epoch: 3 }),
      loadRuns: () => new Promise((resolve) => {
        calls.push("runs");
        releaseRuns = resolve;
      }),
      loadSessions: async () => calls.push("sessions"),
      onError: (error) => assert.fail(error),
    });

    poller.start();
    const firstPoll = timers.fireNext();
    await Promise.resolve();
    assert.deepEqual(calls, ["runs", "sessions"]);
    assert.equal(await poller.pollNow(), false);
    assert.deepEqual(calls, ["runs", "sessions"]);

    poller.stop();
    releaseRuns();
    assert.equal(await firstPoll, true);
    assert.deepEqual(timers.delays(), [], "a stopped generation must not schedule in finally");
  });

  it("recovers the repeating poll after a rejected refresh", async () => {
    const timers = createFakeTimers();
    let attempts = 0;
    const errors = [];
    const poller = createArchiveCatalogPoller({
      setTimeoutFn: timers.setTimeoutFn,
      clearTimeoutFn: timers.clearTimeoutFn,
      isEnabled: () => true,
      getSelectedRun: () => null,
      loadRuns: async () => {
        attempts += 1;
        if (attempts === 1) throw new Error("observer offline");
      },
      loadSessions: async () => assert.fail("no run is selected"),
      onError: (error) => errors.push(error),
    });

    poller.start();
    assert.equal(await timers.fireNext(), true);
    assert.equal(errors.length, 1);
    assert.equal(errors[0] instanceof AggregateError, true);
    assert.equal(errors[0].message, "archive catalog refresh failed");
    assert.deepEqual(errors[0].errors.map((error) => error.message), ["observer offline"]);
    assert.deepEqual(timers.delays(), [2000]);

    assert.equal(await timers.fireNext(), true);
    assert.equal(attempts, 2);
    assert.equal(errors.length, 1);
    assert.deepEqual(timers.delays(), [2000]);
    poller.stop();
  });

  it("keeps the poll in flight until every selected-run refresh settles", async () => {
    const timers = createFakeTimers();
    const runFailure = new Error("runs unavailable");
    let runAttempts = 0;
    let sessionAttempts = 0;
    let releaseSessions;
    const errors = [];
    const poller = createArchiveCatalogPoller({
      setTimeoutFn: timers.setTimeoutFn,
      clearTimeoutFn: timers.clearTimeoutFn,
      isEnabled: () => true,
      getSelectedRun: () => ({ runId: "run_one", epoch: 4 }),
      loadRuns: async () => {
        runAttempts += 1;
        if (runAttempts === 1) throw runFailure;
      },
      loadSessions: () => {
        sessionAttempts += 1;
        if (sessionAttempts !== 1) return Promise.resolve();
        return new Promise((resolve) => {
          releaseSessions = resolve;
        });
      },
      onError: (error) => errors.push(error),
    });

    poller.start();
    let firstSettled = false;
    const firstPoll = timers.fireNext().then((result) => {
      firstSettled = true;
      return result;
    });
    await Promise.resolve();
    await Promise.resolve();

    assert.equal(firstSettled, false);
    assert.deepEqual(timers.delays(), [], "no next timer may exist while one request is pending");
    assert.equal(await poller.pollNow(), false);
    assert.equal(runAttempts, 1);
    assert.equal(sessionAttempts, 1);
    assert.deepEqual(errors, []);

    releaseSessions();
    assert.equal(await firstPoll, true);
    assert.equal(errors.length, 1);
    assert.equal(errors[0] instanceof AggregateError, true);
    assert.deepEqual(errors[0].errors, [runFailure]);
    assert.deepEqual(timers.delays(), [2000]);

    assert.equal(await timers.fireNext(), true);
    assert.equal(runAttempts, 2);
    assert.equal(sessionAttempts, 2);
    assert.equal(errors.length, 1);
    assert.deepEqual(timers.delays(), [2000]);
    poller.stop();
  });

  it("isolates a restarted poller from an older in-flight rejection", async () => {
    const timers = createFakeTimers();
    let attempt = 0;
    let rejectOldRequest;
    const errors = [];
    const poller = createArchiveCatalogPoller({
      setTimeoutFn: timers.setTimeoutFn,
      clearTimeoutFn: timers.clearTimeoutFn,
      isEnabled: () => true,
      getSelectedRun: () => null,
      loadRuns: () => {
        attempt += 1;
        if (attempt === 1) {
          return new Promise((_resolve, reject) => {
            rejectOldRequest = reject;
          });
        }
        return Promise.resolve();
      },
      loadSessions: async () => assert.fail("no run is selected"),
      onError: (error) => errors.push(error.message),
    });

    poller.start();
    const oldPoll = timers.fireNext();
    await Promise.resolve();
    poller.stop();
    poller.start();
    const restartedResult = await timers.fireNext();

    rejectOldRequest(new Error("stale observer failure"));
    await oldPoll;
    const currentTimerIds = timers.ids();

    assert.equal(restartedResult, true, "a new generation must not wait for the old request");
    assert.equal(attempt, 2);
    assert.deepEqual(errors, [], "a stale generation must not report into the new login");
    assert.equal(currentTimerIds.length, 1);
    await Promise.resolve();
    assert.deepEqual(
      timers.ids(),
      currentTimerIds,
      "the old finally block must not replace the new generation timer",
    );
    poller.stop();
  });

  it("rejects disabled and stale timer callbacks without starting requests", async () => {
    let enabled = false;
    let nextHandle = 0;
    const callbacks = [];
    const calls = [];
    const poller = createArchiveCatalogPoller({
      setTimeoutFn: (callback) => {
        callbacks.push(callback);
        return nextHandle;
      },
      clearTimeoutFn: () => {},
      isEnabled: () => enabled,
      getSelectedRun: () => undefined,
      loadRuns: async () => calls.push("runs"),
      loadSessions: async () => calls.push("sessions"),
      onError: (error) => assert.fail(error),
    });

    poller.start();
    assert.equal(await poller.pollNow(), false);
    enabled = true;
    poller.start();
    const staleCallback = callbacks[0];
    nextHandle = 1;
    poller.start();
    assert.equal(await staleCallback(), false);
    assert.deepEqual(calls, []);
    assert.equal(await callbacks[1](), true);
    assert.deepEqual(calls, ["runs"]);

    const priorGenerationCallback = callbacks[2];
    poller.stop();
    poller.start();
    assert.equal(await priorGenerationCallback(), false);
    assert.deepEqual(calls, ["runs"]);

    poller.stop();
    assert.equal(await poller.pollNow(), false);
  });

  it("keeps one shared drawer stable across unrelated model updates", () => {
    const invoker = { id: "handoff-trigger" };
    const opened = detailDrawerTransition(null, {
      type: "open",
      view: "handoff",
      invoker,
    });
    assert.deepEqual(opened, {
      state: { view: "handoff", invoker },
      restoreFocus: null,
    });

    const polled = detailDrawerTransition(opened.state, {
      type: "model-update",
      status: "failed_unavailable",
    });
    assert.deepEqual(polled, {
      state: opened.state,
      restoreFocus: null,
    });

    const closed = detailDrawerTransition(polled.state, { type: "close" });
    assert.deepEqual(closed, {
      state: { view: null, invoker: null },
      restoreFocus: invoker,
    });
    assert.deepEqual(detailDrawerTransition(opened.state, {
      type: "close",
      restoreFocus: false,
    }), {
      state: { view: null, invoker: null },
      restoreFocus: null,
    });
    assert.deepEqual(detailDrawerTransition(opened.state, { type: "reset" }), {
      state: { view: null, invoker: null },
      restoreFocus: null,
    });
  });

  it("fail-closes invalid drawer state and accepts both static panels", () => {
    assert.deepEqual(detailDrawerTransition(), {
      state: { view: null, invoker: null },
      restoreFocus: null,
    });
    assert.deepEqual(detailDrawerTransition(
      { view: "unsafe", invoker: "stale" },
      { type: "noop" },
    ), {
      state: { view: null, invoker: null },
      restoreFocus: null,
    });
    assert.deepEqual(detailDrawerTransition(
      { view: "environment", invoker: null },
      { type: "noop" },
    ), {
      state: { view: "environment", invoker: null },
      restoreFocus: null,
    });
    assert.deepEqual(detailDrawerTransition(null, {
      type: "open",
      view: "environment",
    }), {
      state: { view: "environment", invoker: null },
      restoreFocus: null,
    });
    assert.deepEqual(detailDrawerTransition(null, {
      type: "open",
      view: "unsafe",
      invoker: "stale",
    }), {
      state: { view: null, invoker: null },
      restoreFocus: null,
    });
  });

  it("auto-opens only a locally accepted operation and honors dismissal", () => {
    const first = handoffDrawerAutoOpen(null, {
      type: "accepted",
      operationId: "operation_1",
    });
    assert.deepEqual(first, {
      state: {
        operationId: "operation_1",
        dismissedOperationId: "",
      },
      open: true,
    });

    const polled = handoffDrawerAutoOpen(first.state, {
      type: "observed",
      operationId: "operation_1",
    });
    assert.deepEqual(polled, { state: first.state, open: false });

    const dismissed = handoffDrawerAutoOpen(polled.state, {
      type: "dismissed",
      operationId: "operation_1",
    });
    assert.deepEqual(dismissed, {
      state: {
        operationId: "operation_1",
        dismissedOperationId: "operation_1",
      },
      open: false,
    });
    assert.deepEqual(handoffDrawerAutoOpen(dismissed.state, {
      type: "observed",
      operationId: "operation_1",
    }), {
      state: dismissed.state,
      open: false,
    });
    assert.deepEqual(handoffDrawerAutoOpen(dismissed.state, {
      type: "accepted",
      operationId: "operation_1",
    }), {
      state: dismissed.state,
      open: false,
    });

    assert.deepEqual(handoffDrawerAutoOpen(dismissed.state, {
      type: "accepted",
      operationId: "operation_2",
    }), {
      state: {
        operationId: "operation_2",
        dismissedOperationId: "",
      },
      open: true,
    });
  });

  it("ignores malformed operation actions and resets stale state", () => {
    const state = {
      operationId: "operation_1",
      dismissedOperationId: "operation_1",
    };
    assert.deepEqual(handoffDrawerAutoOpen(state, {
      type: "accepted",
      operationId: " operation_2 ",
    }), { state, open: false });
    assert.deepEqual(handoffDrawerAutoOpen(state, {
      type: "dismissed",
      operationId: "operation_other",
    }), { state, open: false });
    assert.deepEqual(handoffDrawerAutoOpen({
      operationId: 7,
      dismissedOperationId: null,
    }, { type: "noop" }), {
      state: { operationId: "", dismissedOperationId: "" },
      open: false,
    });
    assert.deepEqual(handoffDrawerAutoOpen(), {
      state: { operationId: "", dismissedOperationId: "" },
      open: false,
    });
    assert.deepEqual(handoffDrawerAutoOpen(null, {
      type: "dismissed",
      operationId: "",
    }), {
      state: { operationId: "", dismissedOperationId: "" },
      open: false,
    });
    assert.deepEqual(handoffDrawerAutoOpen(state, { type: "reset" }), {
      state: { operationId: "", dismissedOperationId: "" },
      open: false,
    });
  });

  it("keeps narrow archive navigation separate from persisted selection", () => {
    assert.deepEqual(archiveSurfaceTransition("transcript", {
      type: "enter-archive",
    }), {
      surface: "catalog",
      focus: "runs-heading",
    });
    assert.deepEqual(archiveSurfaceTransition("transcript", {
      type: "select-run",
    }), {
      surface: "catalog",
      focus: "sessions-heading",
    });
    assert.deepEqual(archiveSurfaceTransition("catalog", {
      type: "select-session",
    }), {
      surface: "transcript",
      focus: "archive-back",
    });
    assert.deepEqual(archiveSurfaceTransition("transcript", {
      type: "back",
    }), {
      surface: "catalog",
      focus: "selected-session",
    });
    assert.deepEqual(archiveSurfaceTransition("transcript", {
      type: "resize",
    }), {
      surface: "transcript",
      focus: null,
    });
    assert.deepEqual(archiveSurfaceTransition("unsafe", { type: "noop" }), {
      surface: "catalog",
      focus: null,
    });
    assert.deepEqual(
      Object.keys(archiveSurfaceTransition("catalog", { type: "noop" })).toSorted(),
      ["focus", "surface"],
    );
  });

  it("projects neutral empty states without leaking active actions into archives", () => {
    const cases = [
      {
        input: {
          mode: "active",
          capabilityState: "invalid_scope",
          hasConversation: true,
          itemCount: 1,
        },
        expected: {
          visible: true,
          kind: "invalid-scope",
          action: null,
          readOnly: true,
        },
      },
      {
        input: {
          mode: "archive",
          capabilityState: "invalid_scope",
          hasRun: true,
          hasSession: true,
          itemCount: 0,
        },
        expected: {
          visible: true,
          kind: "invalid-scope",
          action: null,
          readOnly: true,
        },
      },
      {
        input: { mode: "active", hasConversation: false, itemCount: 0 },
        expected: {
          visible: true,
          kind: "active-start",
          action: "new-conversation",
          readOnly: false,
        },
      },
      {
        input: { mode: "active", hasConversation: true, itemCount: 0 },
        expected: {
          visible: true,
          kind: "active-ready",
          action: null,
          readOnly: false,
        },
      },
      {
        input: { mode: "archive", hasRun: false, itemCount: 0 },
        expected: {
          visible: true,
          kind: "archive-select-run",
          action: null,
          readOnly: true,
        },
      },
      {
        input: { mode: "archive", hasRun: true, hasSession: false, itemCount: 0 },
        expected: {
          visible: true,
          kind: "archive-select-session",
          action: null,
          readOnly: true,
        },
      },
      {
        input: {
          mode: "archive",
          hasRun: true,
          hasSession: true,
          loading: true,
          itemCount: 0,
        },
        expected: {
          visible: true,
          kind: "archive-loading",
          action: null,
          readOnly: true,
        },
      },
      {
        input: {
          mode: "archive",
          hasRun: true,
          hasSession: true,
          loading: false,
          itemCount: -1,
        },
        expected: {
          visible: true,
          kind: "archive-empty",
          action: null,
          readOnly: true,
        },
      },
      {
        input: { mode: "archive", hasRun: true, hasSession: true, itemCount: 2 },
        expected: {
          visible: false,
          kind: "hidden",
          action: null,
          readOnly: true,
        },
      },
      {
        input: { mode: "active", hasConversation: true, itemCount: "invalid" },
        expected: {
          visible: true,
          kind: "active-ready",
          action: null,
          readOnly: false,
        },
      },
    ];

    for (const { input, expected } of cases) {
      assert.deepEqual(conversationEmptyStateView(input), expected);
    }
    assert.deepEqual(conversationEmptyStateView({
      mode: "active",
      hasConversation: true,
      itemCount: 1,
    }), {
      visible: false,
      kind: "hidden",
      action: null,
      readOnly: false,
    });
    assert.deepEqual(conversationEmptyStateView(), {
      visible: true,
      kind: "active-start",
      action: "new-conversation",
      readOnly: false,
    });
  });
});
