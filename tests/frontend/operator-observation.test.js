import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { describe, it } from "node:test";

import {
  createObservationState,
  observationCanContinue,
  observationItemPartition,
  observationSessionLabel,
  observationStreamTelemetryTransition,
  observationTelemetryTransition,
  observationTransition,
  observationView,
} from "../../lab/operator/static/model.js";

const RUN = "run_observed";
const SESSION = "session_observed";
const EPOCH = 7;

function record(id, kind, { runId = RUN, sessionId = SESSION } = {}) {
  return {
    id,
    event: {
      event_id: `event_${id}`,
      run_id: runId,
      sequence: id,
      kind,
      context: {
        session_id: sessionId,
        interaction_id: "interaction_observed",
        turn_id: null,
      },
      payload: {},
    },
  };
}

function eligibility({
  snapshotCursor = 8,
  snapshotCurrent = true,
  lifecycleState = "terminal",
  lifecycleKind = "session.deleted",
  lifecycleCursor = 7,
  eligible = true,
  state = eligible ? "eligible" : "ineligible",
  runId = RUN,
  sessionId = SESSION,
} = {}) {
  return {
    state,
    reasonCode: eligible ? null : "continuation_source_ineligible",
    reason: eligible ? "" : "ineligible",
    eligible,
    source: { runId, sessionId },
    snapshotCursor,
    snapshotCurrent,
    lifecycle: {
      state: lifecycleState,
      kind: lifecycleKind,
      cursor: lifecycleCursor,
    },
  };
}

function selected(cursor = 0, selectionEpoch = EPOCH) {
  return observationTransition(createObservationState(), {
    type: "select",
    runId: RUN,
    sessionId: SESSION,
    cursor,
    selectionEpoch,
  });
}

function transition(previous, action) {
  return observationTransition(previous, { selectionEpoch: EPOCH, ...action });
}

describe("Operator observed-session state", () => {
  it("keeps interaction outcomes live and seals only a session lifecycle terminal", () => {
    const initial = selected();
    assert.deepEqual(initial, {
      scope: { runId: RUN, sessionId: SESSION },
      selectionEpoch: EPOCH,
      connection: "connecting",
      finality: "active",
      cursor: 0,
      outcomeKind: "",
      terminalKind: "",
      terminalCursor: null,
      sealedSnapshotCursor: null,
    });
    assert.equal(observationView(initial).continuationBlocked, true);

    const syncing = transition(initial, { type: "opened" });
    assert.equal(syncing.connection, "syncing");
    let live = transition(syncing, { type: "caught-up", cursor: 1 });
    assert.equal(live.connection, "live");
    assert.equal(observationView(live).label, "관측 중");

    live = transition(live, {
      type: "telemetry",
      record: record(2, "interaction.completed"),
    });
    assert.equal(live.finality, "active");
    assert.equal(live.outcomeKind, "interaction.completed");
    assert.equal(observationView(live).label, "완료 · 관측 중");

    live = transition(live, {
      type: "telemetry",
      record: record(3, "interaction.started"),
    });
    assert.equal(live.finality, "active");
    assert.equal(live.outcomeKind, "");
    live = transition(live, {
      type: "telemetry",
      record: record(4, "generation.started"),
    });
    live = transition(live, {
      type: "telemetry",
      record: record(5, "interaction.rolled_back"),
    });
    assert.equal(live.finality, "active");
    assert.equal(observationView(live).label, "rollback · 관측 중");

    const sealing = transition(live, {
      type: "telemetry",
      record: record(7, "session.deleted"),
    });
    assert.equal(sealing.connection, "live");
    assert.equal(sealing.finality, "sealing");
    assert.equal(sealing.terminalKind, "session.deleted");
    assert.equal(sealing.terminalCursor, 7);
    assert.equal(observationView(sealing).label, "종료 기록 확정 중");

    const verdict = eligibility();
    const sealed = transition(sealing, {
      type: "snapshot-refreshed",
      terminalCursor: 7,
      snapshotCursor: 8,
      eligibility: verdict,
    });
    assert.equal(sealed.finality, "sealed");
    assert.equal(sealed.cursor, 7, "archive refresh must not jump the open SSE cursor");
    assert.equal(sealed.sealedSnapshotCursor, 8);
    assert.equal(observationCanContinue(sealed, verdict, 8), true);
    assert.equal(observationView(sealed, verdict, 8).continuationBlocked, false);
    assert.equal(observationView(sealed, verdict, 8).label, "종료");

    const postTerminal = transition(sealed, {
      type: "telemetry",
      record: record(9, "snapshot.created"),
    });
    assert.equal(postTerminal.connection, "live");
    assert.equal(postTerminal.finality, "invalid");
    assert.equal(postTerminal.sealedSnapshotCursor, null);
    assert.equal(observationCanContinue(postTerminal, verdict, 8), false);
  });

  it("bootstraps a historical terminal snapshot but waits for exact-stream catch-up", () => {
    const verdict = eligibility({ snapshotCursor: 9, lifecycleCursor: 7 });
    const bootstrapped = transition(selected(9), {
      type: "bootstrap-snapshot",
      snapshotCursor: 9,
      eligibility: verdict,
    });
    assert.equal(bootstrapped.finality, "sealed");
    assert.equal(bootstrapped.connection, "connecting");
    assert.equal(observationCanContinue(bootstrapped, verdict, 9), false);

    const syncing = transition(bootstrapped, { type: "opened" });
    assert.equal(observationCanContinue(syncing, verdict, 9), false);
    const caughtUp = transition(syncing, { type: "caught-up", cursor: 9 });
    assert.equal(observationCanContinue(caughtUp, verdict, 9), true);

    const replay = transition(caughtUp, {
      type: "telemetry",
      record: record(9, "session.deleted"),
    });
    assert.equal(replay, caughtUp, "equal cursor is an idempotent replay");
    const unexpected = transition(caughtUp, {
      type: "telemetry",
      record: record(10, "snapshot.created"),
    });
    assert.equal(unexpected.finality, "invalid");
  });

  it("deduplicates exact replays but rejects regressed scoped stream cursors", () => {
    const current = transition(selected(103), { type: "caught-up", cursor: 103 });
    const replay = transition(current, {
      type: "telemetry",
      record: record(103, "generation.delta"),
    });
    assert.equal(replay, current);

    const advanced = transition(replay, {
      type: "telemetry",
      record: record(104, "generation.delta"),
    });
    assert.equal(advanced.cursor, 104);
    assert.equal(advanced.connection, "live");

    const regressed = transition(advanced, {
      type: "telemetry",
      record: record(102, "generation.delta"),
    });
    assert.equal(regressed.cursor, 104);
    assert.equal(regressed.connection, "unavailable");
    assert.equal(regressed.finality, "active");
  });

  it("validates equal-cursor scope and ignores queued events from an old selection", () => {
    const current = transition(selected(103), { type: "caught-up", cursor: 103 });
    const wrongScopeReplay = transition(current, {
      type: "telemetry",
      record: record(103, "generation.delta", { sessionId: "session_other" }),
    });
    assert.equal(wrongScopeReplay.connection, "unavailable");
    assert.equal(wrongScopeReplay.finality, "invalid");

    const nextEpoch = EPOCH + 1;
    const selectedB = observationTransition(createObservationState(), {
      type: "select",
      runId: RUN,
      sessionId: "session_b",
      cursor: 103,
      selectionEpoch: nextEpoch,
    });
    const queuedFromA = observationTelemetryTransition(
      selectedB,
      record(104, "generation.delta"),
      EPOCH,
    );
    assert.equal(queuedFromA.state, selectedB);
    assert.equal(queuedFromA.append, false);

    const currentForB = observationTelemetryTransition(
      selectedB,
      record(104, "generation.delta", { sessionId: "session_b" }),
      nextEpoch,
    );
    assert.equal(currentForB.state.cursor, 104);
    assert.equal(currentForB.append, true);
  });

  it("drops a queued source A callback after source B becomes current", () => {
    class FakeEventSource {
      listeners = new Map();

      addEventListener(kind, listener) {
        this.listeners.set(kind, listener);
      }

      emit(kind, data) {
        this.listeners.get(kind)?.({ data });
      }
    }

    const sourceA = new FakeEventSource();
    const sourceB = new FakeEventSource();
    const nextEpoch = EPOCH + 1;
    let currentSource = sourceA;
    let current = selected(103);
    const appended = [];

    const bind = (source, selectionEpoch) => {
      source.addEventListener("telemetry", ({ data }) => {
        const telemetry = observationStreamTelemetryTransition(current, data, {
          source,
          currentSource,
          selectionEpoch,
        });
        if (!telemetry.current) return;
        current = telemetry.state;
        if (telemetry.append) appended.push(data);
      });
    };
    bind(sourceA, EPOCH);

    currentSource = sourceB;
    current = observationTransition(createObservationState(), {
      type: "select",
      runId: RUN,
      sessionId: "session_b",
      cursor: 103,
      selectionEpoch: nextEpoch,
    });
    bind(sourceB, nextEpoch);

    sourceA.emit("telemetry", record(104, "generation.delta"));
    assert.equal(current.cursor, 103);
    assert.deepEqual(appended, []);

    const forB = record(104, "generation.delta", { sessionId: "session_b" });
    sourceB.emit("telemetry", forB);
    assert.equal(current.cursor, 104);
    assert.deepEqual(appended, [forB]);

    assert.deepEqual(observationStreamTelemetryTransition(current, forB), {
      state: current,
      append: false,
      current: false,
    });
  });

  it("keeps a stale active snapshot locked until the exact stream reaches terminal", () => {
    const staleActive = eligibility({
      snapshotCursor: 8,
      snapshotCurrent: false,
      lifecycleState: "active",
      lifecycleKind: null,
      lifecycleCursor: null,
      eligible: false,
    });
    let state = transition(selected(8), {
      type: "bootstrap-snapshot",
      snapshotCursor: 8,
      eligibility: staleActive,
    });
    assert.equal(state.finality, "active");
    assert.equal(observationCanContinue(state, staleActive, 8), false);

    state = transition(state, { type: "opened" });
    state = transition(state, { type: "caught-up", cursor: 8 });
    state = transition(state, {
      type: "telemetry",
      record: record(9, "interaction.started"),
    });
    state = transition(state, {
      type: "telemetry",
      record: record(10, "session.deleted"),
    });
    assert.equal(state.finality, "sealing");

    const terminal = eligibility({
      snapshotCursor: 10,
      lifecycleCursor: 10,
    });
    state = transition(state, {
      type: "snapshot-refreshed",
      terminalCursor: 10,
      snapshotCursor: 10,
      eligibility: terminal,
    });
    assert.equal(state.finality, "sealed");
    assert.equal(observationCanContinue(state, terminal, 10), true);
  });

  it("keeps poison locked and streaming while it waits for delete or expiry", () => {
    let state = transition(selected(), { type: "opened" });
    state = transition(state, { type: "caught-up", cursor: 1 });
    state = transition(state, {
      type: "telemetry",
      record: record(2, "interaction.poisoned"),
    });
    assert.equal(state.finality, "poisoned");
    assert.equal(state.connection, "live");
    assert.equal(observationView(state).label, "상태 불명");

    state = transition(state, {
      type: "telemetry",
      record: record(3, "interaction.completed"),
    });
    assert.equal(state.finality, "poisoned");
    const sealing = transition(state, {
      type: "telemetry",
      record: record(4, "session.expired"),
    });
    assert.equal(sealing.finality, "sealing");
    const poisonedVerdict = eligibility({
      snapshotCursor: 4,
      lifecycleState: "poisoned",
      lifecycleKind: null,
      lifecycleCursor: 2,
      eligible: false,
    });
    const checked = transition(sealing, {
      type: "snapshot-refreshed",
      terminalCursor: 4,
      snapshotCursor: 4,
      eligibility: poisonedVerdict,
    });
    assert.equal(checked.finality, "poisoned");
    assert.equal(checked.connection, "live");
    assert.equal(observationCanContinue(checked, poisonedVerdict, 4), false);

    const stalePoisoned = eligibility({
      snapshotCursor: 2,
      snapshotCurrent: false,
      lifecycleState: "poisoned",
      lifecycleKind: null,
      lifecycleCursor: 1,
      eligible: false,
    });
    const bootstrapped = transition(selected(2), {
      type: "bootstrap-snapshot",
      snapshotCursor: 2,
      eligibility: stalePoisoned,
    });
    assert.equal(bootstrapped.finality, "poisoned");
    assert.equal(transition(bootstrapped, {
      type: "telemetry",
      record: record(3, "session.expired"),
    }).finality, "sealing");
  });

  it("fences terminal refresh by selection generation, terminal cursor, and stream health", () => {
    let sealing = transition(selected(), {
      type: "telemetry",
      record: record(7, "session.deleted"),
    });
    const verdict = eligibility();
    assert.equal(observationTransition(sealing, {
      type: "snapshot-refreshed",
      selectionEpoch: EPOCH + 1,
      terminalCursor: 7,
      snapshotCursor: 8,
      eligibility: verdict,
    }), sealing);
    assert.equal(transition(sealing, {
      type: "snapshot-refreshed",
      terminalCursor: 6,
      snapshotCursor: 8,
      eligibility: verdict,
    }), sealing);
    for (const malformedLifecycle of [
      { state: "terminal", kind: "interaction.completed", cursor: 7 },
      { state: "terminal", kind: "session.deleted", cursor: null },
      { state: "terminal", kind: "session.deleted", cursor: 0 },
      { state: "terminal", kind: "session.expired", cursor: 7 },
      { state: "terminal", kind: "session.deleted", cursor: 6 },
    ]) {
      const rejected = transition(sealing, {
        type: "snapshot-refreshed",
        terminalCursor: 7,
        snapshotCursor: 8,
        eligibility: { ...verdict, lifecycle: malformedLifecycle },
      });
      assert.equal(rejected.finality, "invalid");
    }

    sealing = transition(sealing, { type: "stream-unavailable" });
    assert.equal(sealing.connection, "unavailable");
    assert.equal(sealing.finality, "invalid");
    assert.equal(transition(sealing, {
      type: "snapshot-refreshed",
      terminalCursor: 7,
      snapshotCursor: 8,
      eligibility: verdict,
    }), sealing);

    const activeUnavailable = transition(selected(), { type: "stream-unavailable" });
    assert.equal(activeUnavailable.connection, "unavailable");
    assert.equal(activeUnavailable.finality, "active");
    const reopened = transition(activeUnavailable, { type: "opened" });
    assert.equal(reopened.connection, "syncing");
  });

  it("fails closed for stale, contradictory, malformed, or cross-scope state", () => {
    const base = selected(8);
    for (const verdict of [
      eligibility({ snapshotCursor: 8, snapshotCurrent: false, eligible: false }),
      eligibility({
        snapshotCursor: 8,
        lifecycleState: "invalid",
        lifecycleKind: null,
        lifecycleCursor: null,
        eligible: false,
      }),
      null,
    ]) {
      const result = transition(base, {
        type: "bootstrap-snapshot",
        snapshotCursor: 8,
        eligibility: verdict,
      });
      assert.equal(result.finality, "invalid");
    }
    const active = transition(base, {
      type: "bootstrap-snapshot",
      snapshotCursor: 8,
      eligibility: eligibility({
        snapshotCursor: 8,
        lifecycleState: "active",
        lifecycleKind: null,
        lifecycleCursor: null,
        eligible: false,
      }),
    });
    assert.equal(active.finality, "active");
    const wrongBoundary = transition(base, {
      type: "bootstrap-snapshot",
      snapshotCursor: 7,
      eligibility: eligibility({ snapshotCursor: 7 }),
    });
    assert.equal(wrongBoundary.finality, "invalid");

    const crossScope = transition(selected(), {
      type: "telemetry",
      record: record(1, "interaction.started", { sessionId: "session_other" }),
    });
    assert.equal(crossScope.connection, "unavailable");
    assert.equal(crossScope.finality, "invalid");
    assert.equal(observationView(crossScope).continuationBlocked, true);

    const invalid = transition(crossScope, {
      type: "telemetry",
      record: record(2, "generation.started"),
    });
    assert.equal(invalid.cursor, 2);
    assert.equal(invalid.finality, "invalid");
  });

  it("keeps malformed reducer actions inert and malformed freshness fail closed", () => {
    const idle = createObservationState();
    assert.equal(observationTransition(idle, { type: "noop" }), idle);
    for (const action of [
      { type: "select", runId: null, sessionId: SESSION, selectionEpoch: EPOCH },
      { type: "select", runId: ` ${RUN}`, sessionId: SESSION, selectionEpoch: EPOCH },
      { type: "select", runId: RUN, sessionId: "", selectionEpoch: EPOCH },
      { type: "select", runId: RUN, sessionId: SESSION, cursor: true, selectionEpoch: EPOCH },
      { type: "select", runId: RUN, sessionId: SESSION, cursor: -1, selectionEpoch: EPOCH },
      { type: "select", runId: RUN, sessionId: SESSION, selectionEpoch: 0 },
      { type: "select", runId: RUN, sessionId: SESSION, selectionEpoch: true },
    ]) assert.equal(observationTransition(idle, action), idle);

    const current = selected(3);
    assert.equal(transition(current, { type: "noop" }), current);
    assert.equal(observationTransition(current, {
      type: "opened",
      selectionEpoch: EPOCH + 1,
    }), current);
    for (const cursor of [2, null]) {
      const unavailable = transition(current, { type: "caught-up", cursor });
      assert.equal(unavailable.connection, "unavailable");
    }
    for (const malformed of [
      null,
      { id: 0, event: record(1, "interaction.started").event },
      record(4, "interaction.started", { runId: "run_other" }),
    ]) {
      assert.equal(
        transition(current, { type: "telemetry", record: malformed }).connection,
        "unavailable",
      );
    }
    assert.deepEqual(transition(current, { type: "reset" }), createObservationState());
    assert.equal(observationView().label, "대기");
    assert.equal(observationView({
      connection: "live",
      finality: "sealing",
      terminalKind: "unknown",
    }).label, "기록 확정 중");
    assert.equal(observationView({
      connection: "live",
      finality: "sealed",
      terminalKind: "unknown",
    }).label, "기록 확정");
  });

  it("requires every exact sealed-snapshot condition before continuation", () => {
    const verdict = eligibility({ snapshotCursor: 9, lifecycleCursor: 7 });
    let state = transition(selected(9), {
      type: "bootstrap-snapshot",
      snapshotCursor: 9,
      eligibility: verdict,
    });
    state = transition(state, { type: "caught-up", cursor: 9 });
    assert.equal(observationCanContinue(state, verdict, 9), true);
    for (const [changedState, changedEligibility, cursor] of [
      [{ ...state, connection: "syncing" }, verdict, 9],
      [{ ...state, finality: "active" }, verdict, 9],
      [{ ...state, sealedSnapshotCursor: 8 }, verdict, 9],
      [state, { ...verdict, state: "ineligible" }, 9],
      [state, { ...verdict, eligible: false }, 9],
      [state, { ...verdict, snapshotCurrent: false }, 9],
      [state, { ...verdict, snapshotCursor: 8 }, 9],
      [state, { ...verdict, source: { ...verdict.source, runId: "other" } }, 9],
      [state, { ...verdict, source: { ...verdict.source, sessionId: "other" } }, 9],
      [state, { ...verdict, lifecycle: { ...verdict.lifecycle, state: "active" } }, 9],
      [state, { ...verdict, lifecycle: { ...verdict.lifecycle, kind: "session.expired" } }, 9],
      [state, { ...verdict, lifecycle: { ...verdict.lifecycle, cursor: 6 } }, 9],
      [state, verdict, null],
      [state, verdict, -1],
      [state, verdict, 8],
    ]) assert.equal(observationCanContinue(changedState, changedEligibility, cursor), false);
  });

  it("labels non-current sessions and partitions immutable rows from live-only rows", () => {
    assert.equal(observationSessionLabel(
      { runId: RUN, sessionId: SESSION },
      { runId: RUN, sessionId: SESSION },
    ), "현재 Operator 세션");
    assert.equal(observationSessionLabel(
      { runId: RUN, sessionId: "session_external" },
      { runId: RUN, sessionId: SESSION },
    ), "관측 세션");
    assert.equal(observationSessionLabel({ runId: RUN }, null), "관측 세션");

    const archived = record(1, "interaction.started");
    const live = record(2, "generation.started");
    assert.equal(observationItemPartition(
      { record: archived },
      [archived],
      [archived, live],
    ), "snapshot");
    assert.equal(observationItemPartition(
      { turn: { records: [archived, live] } },
      [archived],
      [archived, live],
    ), "live-tail");
    assert.equal(observationItemPartition(null, null, null), "snapshot");
    assert.equal(observationItemPartition(
      { turn: { records: "legacy" } },
      [{ malformed: true }],
      [{ malformed: true }],
    ), "snapshot");
  });

  it("wires one persistent exact-scope tail behind a race-fenced snapshot refresh", async () => {
    const [controller, markup, styles] = await Promise.all([
      readFile(new URL("../../lab/operator/static/app.js", import.meta.url), "utf8"),
      readFile(new URL("../../lab/operator/static/index.html", import.meta.url), "utf8"),
      readFile(new URL("../../lab/operator/static/app.css", import.meta.url), "utf8"),
    ]);

    assert.match(controller, /createArchiveCatalogPoller\(/);
    assert.doesNotMatch(controller, /const ARCHIVE_POLL_MS = 2000;/);
    assert.match(controller, /function startObservationStream\(\)/);
    assert.match(
      controller,
      /queryPath\("\/v1\/observations\/stream", \{[\s\S]*run_id:[\s\S]*session_id:[\s\S]*after:/,
    );
    assert.match(controller, /after: state\.archive\.snapshotCursor/);
    assert.match(controller, /createEventSourceOwner\(\)/);
    assert.match(controller, /eventSourceOwner\.replace\([\s\S]*withCredentials: true/);
    assert.doesNotMatch(controller, /new EventSource\(/);
    assert.match(controller, /state\.observationSelectionEpoch \+= 1/);
    assert.match(controller, /terminalCursor: next\.terminalCursor/);
    assert.match(controller, /selectionEpoch === state\.observationSelectionEpoch/);
    assert.match(controller, /observationStreamTelemetryTransition\(prior, record, \{/);
    assert.match(controller, /currentSource: eventSourceOwner\.current\(\)/);
    assert.match(controller, /if \(!telemetry\.current\) return/);
    assert.match(controller, /if \(!telemetry\.append\) return/);
    assert.match(controller, /observationCanContinue\(/);
    assert.match(controller, /next\.finality !== "sealing"/);
    assert.doesNotMatch(
      controller,
      /next\.finality !== "sealing"[\s\S]{0,240}source\.close\(\)/,
    );
    assert.doesNotMatch(controller, /external runner|runner timeout|budget timeout/i);

    assert.match(markup, /관측 세션/);
    assert.match(markup, /immutable snapshot/i);
    assert.match(styles, /\.message\[data-partition="live-tail"\]/);
    assert.match(styles, /\.message\[data-live-boundary="true"\]::before/);
  });
});
