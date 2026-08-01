import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { describe, it } from "node:test";

import {
  createObservationState,
  observationItemPartition,
  observationSessionLabel,
  observationTransition,
  observationView,
} from "../../lab/operator/static/model.js";

const RUN = "run_observed";
const SESSION = "session_observed";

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

describe("Operator observed-session state", () => {
  it("blocks continuation from manual selection through live tail until a terminal snapshot is sealed", () => {
    const selected = observationTransition(createObservationState(), {
      type: "select",
      runId: RUN,
      sessionId: SESSION,
    });
    assert.deepEqual(selected, {
      scope: { runId: RUN, sessionId: SESSION },
      phase: "connecting",
      cursor: 0,
      terminalKind: "",
    });
    assert.equal(observationView(selected).continuationBlocked, true);

    const syncing = observationTransition(selected, { type: "opened" });
    assert.equal(syncing.phase, "syncing");
    const live = observationTransition(syncing, { type: "caught-up", cursor: 4 });
    assert.equal(live.phase, "live");
    assert.equal(live.cursor, 4);
    assert.equal(observationView(live).label, "관측 중");

    const sealing = observationTransition(live, {
      type: "telemetry",
      record: record(5, "interaction.completed"),
    });
    assert.equal(sealing.phase, "sealing");
    assert.equal(sealing.cursor, 5);
    assert.equal(sealing.terminalKind, "interaction.completed");
    assert.equal(observationView(sealing).continuationBlocked, true);
    assert.equal(observationView(sealing).label, "완료 기록 확정 중");

    const sealed = observationTransition(sealing, {
      type: "snapshot-refreshed",
      snapshotReady: true,
      eligibilityChecked: true,
    });
    assert.equal(sealed.phase, "sealed");
    assert.equal(observationView(sealed).continuationBlocked, false);
    assert.equal(observationView(sealed).label, "완료");
  });

  it("rejects malformed or cross-session telemetry instead of mixing observation scopes", () => {
    const idle = createObservationState();
    assert.equal(observationTransition(idle, {
      type: "select",
      runId: " run_observed",
      sessionId: SESSION,
    }), idle);

    const selected = observationTransition(idle, {
      type: "select",
      runId: RUN,
      sessionId: SESSION,
    });
    const first = observationTransition(selected, {
      type: "telemetry",
      record: record(1, "interaction.started"),
    });
    assert.equal(first.cursor, 1);
    assert.equal(first.phase, "connecting");

    assert.equal(observationTransition(first, {
      type: "telemetry",
      record: record(1, "interaction.started"),
    }), first);

    const rejected = observationTransition(first, {
      type: "telemetry",
      record: record(2, "interaction.started", { sessionId: "session_other" }),
    });
    assert.equal(rejected.phase, "unavailable");
    assert.equal(rejected.cursor, 1);
    assert.equal(observationView(rejected).label, "상태 불명");
    assert.equal(observationView(rejected).continuationBlocked, true);
  });

  it("starts at the immutable snapshot cursor and ignores records at or before that boundary", () => {
    const selected = observationTransition(createObservationState(), {
      type: "select",
      runId: RUN,
      sessionId: SESSION,
      cursor: 9,
    });
    const replayed = observationTransition(selected, {
      type: "telemetry",
      record: record(9, "interaction.completed"),
    });
    assert.equal(replayed.phase, "connecting");
    assert.equal(replayed.cursor, 9);
    assert.equal(replayed.terminalKind, "");
  });

  it("uses only factual Target lifecycle labels and never unlocks an uncertain boundary", () => {
    const terminalCases = [
      ["interaction.completed", "완료 기록 확정 중", "완료"],
      ["interaction.rolled_back", "rollback 기록 확정 중", "rollback"],
      ["session.deleted", "종료 기록 확정 중", "종료"],
      ["session.expired", "만료 기록 확정 중", "만료"],
      ["interaction.poisoned", "상태 불명 기록 확정 중", "상태 불명"],
    ];
    for (const [kind, sealingLabel, sealedLabel] of terminalCases) {
      const selected = observationTransition(createObservationState(), {
        type: "select",
        runId: RUN,
        sessionId: SESSION,
      });
      const sealing = observationTransition(selected, {
        type: "telemetry",
        record: record(7, kind),
      });
      assert.equal(sealing.phase, "sealing");
      assert.equal(observationView(sealing).label, sealingLabel);
      assert.doesNotMatch(observationView(sealing).label, /runner|budget|timeout/i);

      const failedSeal = observationTransition(sealing, {
        type: "snapshot-refreshed",
        snapshotReady: false,
        eligibilityChecked: true,
      });
      assert.equal(failedSeal.phase, "unavailable");
      assert.equal(observationView(failedSeal).continuationBlocked, true);

      const sealed = observationTransition(sealing, {
        type: "snapshot-refreshed",
        snapshotReady: true,
        eligibilityChecked: true,
      });
      assert.equal(observationView(sealed).label, sealedLabel);
    }

    const selected = observationTransition(createObservationState(), {
      type: "select",
      runId: RUN,
      sessionId: SESSION,
    });
    const unavailable = observationTransition(selected, { type: "stream-unavailable" });
    assert.equal(unavailable.phase, "unavailable");
    assert.equal(observationView(unavailable).label, "상태 불명");
    assert.equal(observationView(unavailable).continuationBlocked, true);
    assert.deepEqual(observationTransition(unavailable, { type: "reset" }), {
      scope: null,
      phase: "idle",
      cursor: 0,
      terminalKind: "",
    });
  });

  it("labels non-current sessions as observed and partitions immutable snapshot rows from live-only rows", () => {
    assert.equal(observationSessionLabel(
      { runId: RUN, sessionId: SESSION },
      { runId: RUN, sessionId: SESSION },
    ), "현재 Operator 세션");
    assert.equal(observationSessionLabel(
      { runId: RUN, sessionId: "session_external" },
      { runId: RUN, sessionId: SESSION },
    ), "관측 세션");
    assert.equal(observationSessionLabel(
      { runId: RUN },
      { runId: RUN, sessionId: SESSION },
    ), "관측 세션");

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
    assert.equal(observationItemPartition(
      { type: "assistant" },
      [archived],
      [live],
    ), "snapshot");
  });

  it("keeps malformed reducer actions and legacy item shapes inert", () => {
    const idle = createObservationState();
    assert.equal(observationTransition(idle, { type: "noop" }), idle);
    assert.equal(observationTransition(idle, {
      type: "select",
      runId: null,
      sessionId: SESSION,
    }), idle);
    assert.equal(observationTransition(idle, {
      type: "select",
      runId: "",
      sessionId: SESSION,
    }), idle);
    assert.equal(observationTransition(idle, {
      type: "select",
      runId: RUN,
      sessionId: SESSION,
      cursor: true,
    }), idle);
    assert.equal(observationTransition(idle, {
      type: "select",
      runId: RUN,
      sessionId: SESSION,
      cursor: -1,
    }), idle);
    assert.equal(observationTransition(idle, {
      type: "snapshot-refreshed",
      snapshotReady: true,
      eligibilityChecked: true,
    }), idle);

    const selected = observationTransition(idle, {
      type: "select",
      runId: RUN,
      sessionId: SESSION,
    });
    for (const invalid of [
      null,
      { id: 0, event: record(1, "interaction.started").event },
      record(1, "interaction.started", { runId: "run_other" }),
    ]) {
      assert.equal(
        observationTransition(selected, { type: "telemetry", record: invalid }).phase,
        "unavailable",
      );
    }
    assert.equal(observationView({ phase: "sealing", terminalKind: "unknown" }).label, "기록 확정 중");
    assert.equal(observationView({ phase: "sealed", terminalKind: "unknown" }).label, "기록 확정");
    assert.equal(observationView().label, "대기");

    assert.equal(observationSessionLabel(null, null), "관측 세션");
    assert.equal(observationSessionLabel(
      { runId: RUN, sessionId: SESSION },
      { runId: RUN },
    ), "관측 세션");
    assert.equal(observationItemPartition(null, null, null), "snapshot");
    assert.equal(observationItemPartition(
      { turn: { records: "legacy" } },
      [{ malformed: true }],
      [{ malformed: true }],
    ), "snapshot");
  });

  it("wires one exact-scope live tail behind a bounded two-second catalog poll", async () => {
    const [controller, markup, styles] = await Promise.all([
      readFile(new URL("../../lab/operator/static/app.js", import.meta.url), "utf8"),
      readFile(new URL("../../lab/operator/static/index.html", import.meta.url), "utf8"),
      readFile(new URL("../../lab/operator/static/app.css", import.meta.url), "utf8"),
    ]);

    assert.match(controller, /const ARCHIVE_POLL_MS = 2000;/);
    assert.match(controller, /function scheduleArchivePolling\(\)/);
    assert.match(controller, /loadRuns\(\{ refresh: true \}\)/);
    assert.match(controller, /loadSessions\(\{ refresh: true/);
    assert.match(controller, /function startObservationStream\(\)/);
    assert.match(
      controller,
      /queryPath\("\/v1\/observations\/stream", \{[\s\S]*run_id:[\s\S]*session_id:[\s\S]*after:/,
    );
    assert.match(controller, /snapshot_cursor/);
    assert.match(controller, /after: state\.archive\.snapshotCursor/);
    assert.doesNotMatch(controller, /after:\s*0/);
    assert.match(controller, /new EventSource\([\s\S]*withCredentials: true/);
    assert.match(controller, /function refreshObservationSnapshot\(/);
    assert.match(
      controller,
      /observationView\(state\.observation\)\.continuationBlocked/,
    );
    assert.match(
      controller,
      /liveRecords: state\.live\.records/,
    );
    assert.match(controller, /observationItemPartition\(/);
    assert.doesNotMatch(controller, /external runner|runner timeout|budget timeout/i);

    assert.match(markup, /관측 세션/);
    assert.match(markup, /immutable snapshot/i);
    assert.match(styles, /\.message\[data-partition="live-tail"\]/);
    assert.match(styles, /\.message\[data-live-boundary="true"\]::before/);
  });
});
