import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  AUTH_PROBE_THROTTLE_MS,
  createAuthProbe,
  createEpochCapture,
  createSingleFlight,
} from "../../lab/operator/static/auth-probe.js";

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, reject, resolve };
}

function fixture({ requestConversation = async () => ({ conversation: null }) } = {}) {
  const calls = {
    authenticated: [],
    offline: [],
    unauthorized: [],
  };
  let authEpoch = 1;
  let now = 1_000;
  let sending = false;
  const probe = createAuthProbe({
    getAuthEpoch: () => authEpoch,
    isSending: () => sending,
    now: () => now,
    requestConversation,
    onAuthenticated: (value) => calls.authenticated.push(value),
    onOffline: (error) => calls.offline.push(error),
    onUnauthorized: (error) => calls.unauthorized.push(error),
  });
  return {
    calls,
    probe,
    advanceEpoch() {
      authEpoch += 1;
    },
    advanceTime(milliseconds) {
      now += milliseconds;
    },
    setSending(value) {
      sending = value;
    },
  };
}

describe("Operator authentication probe", () => {
  it("shares one in-flight request and reports an authenticated session", async () => {
    const pending = deferred();
    let requests = 0;
    const context = fixture({
      requestConversation: () => {
        requests += 1;
        return pending.promise;
      },
    });

    const first = context.probe.probe();
    const second = context.probe.probe();
    assert.equal(first, second);
    assert.equal(requests, 0);

    pending.resolve({ conversation: { id: "conversation-one" } });
    assert.deepEqual(await first, { status: "authenticated" });
    assert.equal(requests, 1);
    assert.deepEqual(context.calls.authenticated, [
      { conversation: { id: "conversation-one" } },
    ]);
    assert.deepEqual(context.calls.offline, []);
    assert.deepEqual(context.calls.unauthorized, []);
  });

  it("skips probes while a message is running and for thirty seconds", async () => {
    let requests = 0;
    const context = fixture({
      requestConversation: async () => {
        requests += 1;
        return {};
      },
    });
    context.setSending(true);
    assert.deepEqual(
      await context.probe.probe(),
      { status: "skipped", reason: "sending" },
    );
    assert.equal(requests, 0);

    context.setSending(false);
    assert.deepEqual(await context.probe.probe(), { status: "authenticated" });
    context.advanceTime(AUTH_PROBE_THROTTLE_MS - 1);
    assert.deepEqual(
      await context.probe.probe(),
      { status: "skipped", reason: "throttled" },
    );
    context.advanceTime(1);
    assert.deepEqual(await context.probe.probe(), { status: "authenticated" });
    assert.equal(requests, 2);
  });

  it("does not replace a message's busy state when a prior probe settles", async () => {
    const successful = deferred();
    const successContext = fixture({ requestConversation: () => successful.promise });
    const successProbe = successContext.probe.probe();
    successContext.setSending(true);
    successful.resolve({});
    assert.deepEqual(
      await successProbe,
      { status: "skipped", reason: "sending" },
    );
    assert.deepEqual(successContext.calls.authenticated, []);

    const failed = deferred();
    const failureContext = fixture({ requestConversation: () => failed.promise });
    const failureProbe = failureContext.probe.probe();
    failureContext.setSending(true);
    failed.reject({ status: 503 });
    assert.deepEqual(
      await failureProbe,
      { status: "skipped", reason: "sending" },
    );
    assert.deepEqual(failureContext.calls.offline, []);
  });

  it("still closes an expired authentication boundary during a message", async () => {
    const failed = deferred();
    const context = fixture({ requestConversation: () => failed.promise });
    const probe = context.probe.probe();
    context.setSending(true);
    const unauthorized = { status: 401 };
    failed.reject(unauthorized);

    assert.deepEqual(await probe, { status: "unauthorized" });
    assert.deepEqual(context.calls.unauthorized, [unauthorized]);
    assert.deepEqual(context.calls.offline, []);
  });

  it("resets the throttle after an authentication transition", async () => {
    let requests = 0;
    const context = fixture({
      requestConversation: async () => {
        requests += 1;
        return {};
      },
    });

    await context.probe.probe();
    context.probe.resetThrottle();
    await context.probe.probe();
    assert.equal(requests, 2);
  });

  it("routes only a 401 response to the unauthorized transition", async () => {
    const unauthorized = { status: 401 };
    const context = fixture({
      requestConversation: async () => {
        throw unauthorized;
      },
    });

    assert.deepEqual(await context.probe.probe(), { status: "unauthorized" });
    assert.deepEqual(context.calls.unauthorized, [unauthorized]);
    assert.deepEqual(context.calls.offline, []);
  });

  it("keeps non-401 HTTP and network failures offline", async () => {
    const unavailable = { status: 503 };
    const httpContext = fixture({
      requestConversation: async () => {
        throw unavailable;
      },
    });
    assert.deepEqual(await httpContext.probe.probe(), { status: "offline" });
    assert.deepEqual(httpContext.calls.offline, [unavailable]);
    assert.deepEqual(httpContext.calls.unauthorized, []);

    const networkContext = fixture({
      requestConversation: async () => {
        throw null;
      },
    });
    assert.deepEqual(await networkContext.probe.probe(), { status: "offline" });
    assert.deepEqual(networkContext.calls.offline, [null]);

    const primitiveContext = fixture({
      requestConversation: async () => {
        throw "network failure";
      },
    });
    assert.deepEqual(await primitiveContext.probe.probe(), { status: "offline" });
  });

  it("ignores success and failure from an older authentication epoch", async () => {
    const successful = deferred();
    const successContext = fixture({ requestConversation: () => successful.promise });
    const successProbe = successContext.probe.probe();
    successContext.advanceEpoch();
    successful.resolve({});
    assert.deepEqual(await successProbe, { status: "stale" });
    assert.deepEqual(successContext.calls.authenticated, []);

    const failed = deferred();
    const failureContext = fixture({ requestConversation: () => failed.promise });
    const failureProbe = failureContext.probe.probe();
    failureContext.advanceEpoch();
    failed.reject({ status: 401 });
    assert.deepEqual(await failureProbe, { status: "stale" });
    assert.deepEqual(failureContext.calls.unauthorized, []);
    assert.deepEqual(failureContext.calls.offline, []);
  });
});

describe("Operator session epoch capture", () => {
  it("invalidates every capture made before an authentication transition", () => {
    let epoch = 4;
    const captureEpoch = createEpochCapture(() => epoch);
    const first = captureEpoch();
    const second = captureEpoch();

    assert.equal(first(), true);
    assert.equal(second(), true);
    epoch += 1;
    assert.equal(first(), false);
    assert.equal(second(), false);
    assert.equal(captureEpoch()(), true);
  });

  it("suppresses stale success, failure, and finally continuations", async () => {
    let epoch = 1;
    const captureEpoch = createEpochCapture(() => epoch);

    async function settle(pending, effects) {
      const current = captureEpoch();
      try {
        effects.started += 1;
        await pending;
        if (!current()) return;
        effects.succeeded += 1;
      } catch {
        if (!current()) return;
        effects.failed += 1;
      } finally {
        if (current()) effects.finished += 1;
      }
    }

    const success = deferred();
    const successEffects = { failed: 0, finished: 0, started: 0, succeeded: 0 };
    const successfulWork = settle(success.promise, successEffects);
    epoch += 1;
    success.resolve();
    await successfulWork;
    assert.deepEqual(successEffects, { failed: 0, finished: 0, started: 1, succeeded: 0 });

    const failure = deferred();
    const failureEffects = { failed: 0, finished: 0, started: 0, succeeded: 0 };
    const failedWork = settle(failure.promise, failureEffects);
    epoch += 1;
    failure.reject(new Error("stale"));
    await failedWork;
    assert.deepEqual(failureEffects, { failed: 0, finished: 0, started: 1, succeeded: 0 });
  });

  it("serializes overlapping auth mutations and suppresses a stale owner handler", async () => {
    let activeOwner = null;
    let epoch = 1;
    let mutationCount = 0;
    const captureEpoch = createEpochCapture(() => epoch);
    const singleFlight = createSingleFlight();

    async function authenticate(owner, pending) {
      const token = singleFlight.begin();
      if (token === null) return "busy";
      const current = captureEpoch();
      mutationCount += 1;
      try {
        await pending;
        if (!current()) return "stale";
        activeOwner = owner;
        return "authenticated";
      } finally {
        assert.equal(singleFlight.end(token), true);
      }
    }

    const first = deferred();
    const oldLogin = authenticate("owner-old", first.promise);
    assert.equal(singleFlight.isActive(), true);
    assert.equal(await authenticate("owner-overlap", Promise.resolve()), "busy");
    assert.equal(mutationCount, 1);
    assert.equal(singleFlight.end({}), false);

    epoch += 1;
    first.resolve();
    assert.equal(await oldLogin, "stale");
    assert.equal(singleFlight.isActive(), false);
    assert.equal(activeOwner, null);

    assert.equal(await authenticate("owner-new", Promise.resolve()), "authenticated");
    assert.equal(mutationCount, 2);
    assert.equal(activeOwner, "owner-new");
  });
});
