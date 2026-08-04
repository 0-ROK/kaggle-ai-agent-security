const DRAWER_VIEWS = new Set(["handoff", "environment"]);
const MAX_SESSION_DISCOVERY_IDS = 4000;

function normalizedDiscoveryId(value) {
  return (
    typeof value === "string"
    && value.length > 0
    && value === value.trim()
  ) ? value : "";
}

function uniqueDiscoveryIds(values) {
  const unique = [];
  const seen = new Set();
  for (const value of Array.isArray(values) ? values : []) {
    const id = normalizedDiscoveryId(value);
    if (!id || seen.has(id)) continue;
    seen.add(id);
    unique.push(id);
    if (unique.length === MAX_SESSION_DISCOVERY_IDS) break;
  }
  return unique;
}

function mergeDiscoveryIds(primary, secondary) {
  return uniqueDiscoveryIds([
    ...uniqueDiscoveryIds(primary),
    ...uniqueDiscoveryIds(secondary),
  ]);
}

export function createSessionDiscoveryState(runId = "") {
  return {
    runId: normalizedDiscoveryId(runId),
    baselineReady: false,
    seenIds: [],
    unseenIds: [],
  };
}

function normalizedSessionDiscoveryState(previous) {
  const runId = normalizedDiscoveryId(previous?.runId);
  if (!runId) return createSessionDiscoveryState();
  const seenIds = uniqueDiscoveryIds(previous?.seenIds);
  const seen = new Set(seenIds);
  return {
    runId,
    baselineReady: previous?.baselineReady === true,
    seenIds,
    unseenIds: uniqueDiscoveryIds(previous?.unseenIds).filter((id) => seen.has(id)),
  };
}

export function sessionDiscoveryTransition(previous, action = {}) {
  const current = normalizedSessionDiscoveryState(previous);
  if (action.type === "reset") return createSessionDiscoveryState();
  if (action.type === "select-run") {
    const runId = normalizedDiscoveryId(action.runId);
    return runId === current.runId ? current : createSessionDiscoveryState(runId);
  }
  if (action.type === "sessions-loaded") {
    const runId = normalizedDiscoveryId(action.runId);
    if (!runId || runId !== current.runId) return current;
    const sessionIds = uniqueDiscoveryIds(action.sessionIds);
    const seenIds = mergeDiscoveryIds(sessionIds, current.seenIds);
    if (!current.baselineReady) {
      return { runId, baselineReady: true, seenIds, unseenIds: [] };
    }
    if (action.polling !== true) return { ...current, seenIds };
    const known = new Set(current.seenIds);
    const discovered = sessionIds.filter((id) => !known.has(id));
    return {
      ...current,
      seenIds,
      unseenIds: mergeDiscoveryIds(discovered, current.unseenIds),
    };
  }
  if (action.type === "acknowledge") {
    const runId = normalizedDiscoveryId(action.runId);
    const sessionId = normalizedDiscoveryId(action.sessionId);
    if (action.direct !== true || runId !== current.runId || !sessionId) return current;
    return {
      ...current,
      unseenIds: current.unseenIds.filter((id) => id !== sessionId),
    };
  }
  return current;
}

export function refreshCatalogSelection(previous, catalog, keyOf) {
  if (previous === null || previous === undefined) return null;
  const key = keyOf(previous);
  if (!key) return previous;
  return (Array.isArray(catalog) ? catalog : []).find(
    (candidate) => keyOf(candidate) === key,
  ) || previous;
}

export function createArchiveCatalogPoller({
  setTimeoutFn,
  clearTimeoutFn,
  isEnabled,
  getSelectedRun,
  loadRuns,
  loadSessions,
  onError,
}) {
  let active = false;
  let generation = 0;
  let timer = null;
  let inFlightGeneration = null;

  function clearScheduledTimer() {
    if (timer === null) return;
    clearTimeoutFn(timer);
    timer = null;
  }

  function schedule() {
    clearScheduledTimer();
    if (!active || !isEnabled()) return;
    const scheduledGeneration = generation;
    const handle = setTimeoutFn(() => {
      if (timer !== handle || scheduledGeneration !== generation) return false;
      timer = null;
      return runPoll(scheduledGeneration);
    }, 2000);
    timer = handle;
  }

  async function runPoll(expectedGeneration) {
    if (
      !active
      || expectedGeneration !== generation
      || inFlightGeneration === expectedGeneration
      || !isEnabled()
    ) return false;
    inFlightGeneration = expectedGeneration;
    try {
      const selectedRun = getSelectedRun();
      const requests = [loadRuns()];
      if (selectedRun !== null && selectedRun !== undefined) {
        requests.push(loadSessions(selectedRun));
      }
      const results = await Promise.allSettled(requests);
      const failures = results
        .filter((result) => result.status === "rejected")
        .map((result) => result.reason);
      if (failures.length > 0) {
        throw new AggregateError(failures, "archive catalog refresh failed");
      }
    } catch (error) {
      if (active && expectedGeneration === generation) onError(error);
    } finally {
      if (inFlightGeneration === expectedGeneration) inFlightGeneration = null;
      if (active && expectedGeneration === generation) schedule();
    }
    return true;
  }

  return {
    start() {
      if (!active) {
        active = true;
        generation += 1;
      }
      schedule();
    },
    stop() {
      active = false;
      generation += 1;
      clearScheduledTimer();
    },
    pollNow() {
      return runPoll(generation);
    },
  };
}

function closedDrawerState() {
  return { view: null, invoker: null };
}

function normalizedDrawerState(previous) {
  if (!DRAWER_VIEWS.has(previous?.view)) return closedDrawerState();
  return {
    view: previous.view,
    invoker: previous.invoker ?? null,
  };
}

export function detailDrawerTransition(previous, action = {}) {
  const current = normalizedDrawerState(previous);
  if (action.type === "open") {
    if (!DRAWER_VIEWS.has(action.view)) {
      return { state: closedDrawerState(), restoreFocus: null };
    }
    return {
      state: {
        view: action.view,
        invoker: action.invoker ?? null,
      },
      restoreFocus: null,
    };
  }
  if (action.type === "close") {
    return {
      state: closedDrawerState(),
      restoreFocus: action.restoreFocus === false ? null : current.invoker,
    };
  }
  if (action.type === "reset") {
    return { state: closedDrawerState(), restoreFocus: null };
  }
  return { state: current, restoreFocus: null };
}

function normalizedOperationId(value) {
  return (
    typeof value === "string"
    && value.length > 0
    && value === value.trim()
  ) ? value : "";
}

function normalizedHandoffDrawerState(previous) {
  return {
    operationId: normalizedOperationId(previous?.operationId),
    dismissedOperationId: normalizedOperationId(previous?.dismissedOperationId),
  };
}

export function handoffDrawerAutoOpen(previous, action = {}) {
  const current = normalizedHandoffDrawerState(previous);
  if (action.type === "reset") {
    return {
      state: { operationId: "", dismissedOperationId: "" },
      open: false,
    };
  }
  const operationId = normalizedOperationId(action.operationId);
  if (action.type === "accepted") {
    if (!operationId || current.dismissedOperationId === operationId) {
      return { state: current, open: false };
    }
    return {
      state: { operationId, dismissedOperationId: "" },
      open: true,
    };
  }
  if (action.type === "dismissed") {
    if (operationId !== current.operationId || !operationId) {
      return { state: current, open: false };
    }
    return {
      state: { ...current, dismissedOperationId: operationId },
      open: false,
    };
  }
  return { state: current, open: false };
}

export function archiveSurfaceTransition(previous, action = {}) {
  const surface = previous === "transcript" ? "transcript" : "catalog";
  const transitions = {
    "enter-archive": { surface: "catalog", focus: "runs-heading" },
    "select-run": { surface: "catalog", focus: "sessions-heading" },
    "select-session": { surface: "transcript", focus: "archive-back" },
    back: { surface: "catalog", focus: "selected-session" },
  };
  return transitions[action.type] || { surface, focus: null };
}

export function conversationEmptyStateView(value = {}) {
  const archive = value.mode === "archive";
  const itemCount = Number.isSafeInteger(value.itemCount) && value.itemCount >= 0
    ? value.itemCount
    : 0;
  if (value.capabilityState === "invalid_scope") {
    return {
      visible: true,
      kind: "invalid-scope",
      action: null,
      readOnly: true,
    };
  }
  if (itemCount > 0) {
    return {
      visible: false,
      kind: "hidden",
      action: null,
      readOnly: archive,
    };
  }
  if (!archive) {
    return {
      visible: true,
      kind: value.hasConversation === true ? "active-ready" : "active-start",
      action: value.hasConversation === true ? null : "new-conversation",
      readOnly: false,
    };
  }
  let kind = "archive-select-run";
  if (value.hasRun === true) {
    kind = value.hasSession === true
      ? (value.loading === true ? "archive-loading" : "archive-empty")
      : "archive-select-session";
  }
  return {
    visible: true,
    kind,
    action: null,
    readOnly: true,
  };
}
