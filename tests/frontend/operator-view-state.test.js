import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  detailDrawerTransition,
  handoffDrawerAutoOpen,
} from "../../lab/operator/static/operator-view-state.js";

describe("Operator view-only state", () => {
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
});
