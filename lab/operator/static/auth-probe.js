export const AUTH_PROBE_THROTTLE_MS = 30_000;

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
          onAuthenticated(value);
          return { status: "authenticated" };
        },
        (error) => {
          if (authEpoch !== getAuthEpoch()) return { status: "stale" };
          if (unauthorized(error)) {
            onUnauthorized(error);
            return { status: "unauthorized" };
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
