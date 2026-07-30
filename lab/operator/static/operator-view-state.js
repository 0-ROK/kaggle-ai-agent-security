const DRAWER_VIEWS = new Set(["handoff", "environment"]);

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
    "select-session": { surface: "transcript", focus: "timeline-title" },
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
