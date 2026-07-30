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
