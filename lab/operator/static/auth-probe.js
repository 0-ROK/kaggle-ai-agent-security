export const AUTH_PROBE_THROTTLE_MS = 30_000;

export function createEpochCapture(getEpoch) {
  return function captureEpoch() {
    const epoch = getEpoch();
    return () => getEpoch() === epoch;
  };
}

export function createSingleFlight() {
  let active = null;
  return {
    begin() {
      if (active !== null) return null;
      active = {};
      return active;
    },
    end(token) {
      if (active !== token) return false;
      active = null;
      return true;
    },
    isActive() {
      return active !== null;
    },
  };
}

function unauthorized(error) {
  return typeof error === "object" && error !== null && error.status === 401;
}

export function createAuthProbe({
  getAuthEpoch,
  isSending,
  now,
  requestConversation,
  onAuthenticated,
  onOffline,
  onUnauthorized,
}) {
  let inFlight = null;
  let lastStartedAt = Number.NEGATIVE_INFINITY;

  function probe() {
    if (isSending()) {
      return Promise.resolve({ status: "skipped", reason: "sending" });
    }
    if (inFlight !== null) return inFlight;

    const startedAt = now();
    if (startedAt - lastStartedAt < AUTH_PROBE_THROTTLE_MS) {
      return Promise.resolve({ status: "skipped", reason: "throttled" });
    }

    lastStartedAt = startedAt;
    const authEpoch = getAuthEpoch();
    const settled = Promise.resolve()
      .then(requestConversation)
      .then(
        (value) => {
          if (authEpoch !== getAuthEpoch()) return { status: "stale" };
          if (isSending()) {
            return { status: "skipped", reason: "sending" };
          }
          onAuthenticated(value);
          return { status: "authenticated" };
        },
        (error) => {
          if (authEpoch !== getAuthEpoch()) return { status: "stale" };
          // A 401 is an authentication boundary, so it still wins if a message
          // started after this probe. Non-auth failures must not overwrite the
          // message's busy state.
          if (unauthorized(error)) {
            onUnauthorized(error);
            return { status: "unauthorized" };
          }
          if (isSending()) {
            return { status: "skipped", reason: "sending" };
          }
          onOffline(error);
          return { status: "offline" };
        },
      );
    inFlight = settled.finally(() => {
      inFlight = null;
    });
    return inFlight;
  }

  function resetThrottle() {
    lastStartedAt = Number.NEGATIVE_INFINITY;
  }

  return { probe, resetThrottle };
}
