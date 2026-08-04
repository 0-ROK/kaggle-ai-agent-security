import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  createEventSourceOwner,
  streamRecoveryRoute,
} from "../../lab/operator/static/event-source-owner.js";

class FakeEventSource {
  constructor(label, counters, { closeError = null } = {}) {
    this.label = label;
    this.counters = counters;
    this.closeError = closeError;
    this.closed = false;
    counters.open += 1;
    counters.maxOpen = Math.max(counters.maxOpen, counters.open);
  }

  close() {
    assert.equal(this.closed, false, `${this.label} closed more than once`);
    this.closed = true;
    this.counters.open -= 1;
    this.counters.closed += 1;
    if (this.closeError !== null) throw this.closeError;
  }
}

describe("exclusive Operator EventSource ownership", () => {
  it("keeps at most one source open through repeated active and archive replacements", () => {
    const counters = { open: 0, closed: 0, maxOpen: 0 };
    const created = [];
    const owner = createEventSourceOwner((label) => {
      const source = new FakeEventSource(label, counters);
      created.push(source);
      return source;
    });

    for (let index = 0; index < 50; index += 1) {
      const active = owner.replace(`active-${index}`);
      assert.equal(owner.current(), active);
      assert.equal(owner.isCurrent(active), true);
      const archive = owner.replace(`archive-${index}`);
      assert.equal(active.closed, true);
      assert.equal(owner.current(), archive);
      assert.equal(owner.isCurrent(active), false);
    }

    const current = owner.current();
    assert.equal(owner.release(null), false);
    assert.equal(owner.release(created[0]), false, "a stale callback cannot release the owner");
    assert.equal(owner.current(), current);
    assert.equal(owner.release(current), true);
    assert.equal(owner.current(), null);
    assert.equal(owner.isCurrent(null), false);
    assert.deepEqual(counters, { open: 0, closed: 100, maxOpen: 1 });
    assert.equal(owner.stop(), false, "stop is idempotent after release");
  });

  it("clears ownership before a source close failure escapes", () => {
    const counters = { open: 0, closed: 0, maxOpen: 0 };
    const failure = new Error("close failed");
    const owner = createEventSourceOwner(
      () => new FakeEventSource("broken", counters, { closeError: failure }),
    );
    const source = owner.replace();

    assert.throws(() => owner.stop(), failure);
    assert.equal(owner.current(), null);
    assert.equal(owner.isCurrent(source), false);
    assert.deepEqual(counters, { open: 0, closed: 1, maxOpen: 1 });
  });

  it("rejects an invalid source factory", () => {
    assert.throws(() => createEventSourceOwner(null), /createSource must be a function/);
  });

  it("uses the browser EventSource constructor by default", () => {
    const previous = globalThis.EventSource;
    const calls = [];
    globalThis.EventSource = class {
      constructor(...args) {
        calls.push(args);
      }

      close() {}
    };
    try {
      const owner = createEventSourceOwner();
      const source = owner.replace("/stream", { withCredentials: true });
      assert.equal(owner.current(), source);
      assert.deepEqual(calls, [["/stream", { withCredentials: true }]]);
      assert.equal(owner.stop(), true);
    } finally {
      if (previous === undefined) delete globalThis.EventSource;
      else globalThis.EventSource = previous;
    }
  });

  it("routes recovery without replacing an open archive observation", () => {
    assert.equal(streamRecoveryRoute("active"), "active");
    assert.equal(streamRecoveryRoute("archive"), "preserve");
    assert.equal(streamRecoveryRoute("archive", { restart: true }), "archive");
  });
});
