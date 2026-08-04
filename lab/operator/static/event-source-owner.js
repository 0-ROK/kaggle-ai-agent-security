export function createEventSourceOwner(
  createSource = (url, options) => new EventSource(url, options),
) {
  if (typeof createSource !== "function") {
    throw new TypeError("createSource must be a function");
  }

  let current = null;

  function stop() {
    const source = current;
    current = null;
    if (source === null) return false;
    source.close();
    return true;
  }

  return Object.freeze({
    current: () => current,
    isCurrent: (source) => source !== null && source === current,
    replace(...args) {
      stop();
      const source = createSource(...args);
      current = source;
      return source;
    },
    release(source) {
      if (source === null || source !== current) return false;
      current = null;
      source.close();
      return true;
    },
    stop,
  });
}

export function streamRecoveryRoute(mode, { restart = false } = {}) {
  if (mode !== "archive") return "active";
  return restart ? "archive" : "preserve";
}
