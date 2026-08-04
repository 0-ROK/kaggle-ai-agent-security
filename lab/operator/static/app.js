import {
  appendLiveRecord,
  contextUsageView,
  correlationReference,
  createObservationState,
  createLiveStore,
  eventPayload,
  formatInteractionResult,
  formatTargetSummary,
  liveStoreTruncationView,
  mergeArchiveRecords,
  mergeCatalogRefresh,
  modelSwitchAttemptMatchesOperation,
  modelSwitchRequestAttempt,
  modelTransitionRequiresReconciliation,
  modelTransitionReconciliationIsCurrent,
  modelTransitionTimeline,
  normalizeModelControl,
  normalizeTargetManifest,
  observationCanContinue,
  observationItemPartition,
  observationSessionLabel,
  observationStreamTelemetryTransition,
  observationTransition,
  observationView,
  runCompleteness,
  sandboxWebToolNotice,
  targetProfileView,
  telemetryScopeReference,
  timelineToolPresentation,
  timestampInfo,
} from "/model.js";
import {
  createAuthProbe,
  createEpochCapture,
  createSingleFlight,
} from "/auth-probe.js";
import {
  captureTimelineAnchor,
  handoffOutcome,
  handoffPhaseProgress,
  handoffPollFreshness,
  handoffStageKey,
  handoffStagePresentation,
  isNearTimelineBottom,
  nextTimelineViewport,
  reconcileKeyedStageRows,
  restoreTimelineAnchor,
} from "/handoff.js";
import {
  archiveContinuationSnapshotAfter,
  archiveEventPaginationView,
  advanceContinuationPrefixScan,
  captureConversationAnchor,
  continuationAttemptAfter,
  continuationAttemptFromRecoveryResponse,
  continuationEligibilityAfterResponse,
  continuationEligibilityAfterTransport,
  continuationFailureSelectionMatches,
  continuationPendingView,
  continuationRecoveryView,
  continuationPrefixIdentity,
  continuationPrefixIdentityMatches,
  continuationPrefixScanRequestLimit,
  continuationPrefixScanResult,
  continuationRequestPayload,
  continuationRequestAttempt,
  conversationAnnouncementKey,
  conversationHasServerMessage,
  conversationItemRevision,
  conversationReadFenceMatches,
  conversationScopeKey,
  nextConversationViewport,
  projectConversationTimeline,
  reconcileKeyedConversationRows,
  restoreConversationAnchor,
  startContinuationPrefixScan,
} from "/conversation-timeline.js";
import {
  archiveSurfaceTransition,
  conversationEmptyStateView,
  createArchiveCatalogPoller,
  createSessionDiscoveryState,
  detailDrawerTransition,
  handoffDrawerAutoOpen,
  refreshCatalogSelection,
  sessionDiscoveryTransition,
} from "/operator-view-state.js";
import {
  createEventSourceOwner,
  streamRecoveryRoute,
} from "/event-source-owner.js";

const DEFAULT_MESSAGE_MAX_CHARS = 2000;
const RUN_PAGE_LIMIT = 30;
const SESSION_PAGE_LIMIT = 50;
const EVENT_PAGE_LIMIT = 250;
const MAX_CATALOG_ITEMS = 4000;
const MAX_ARCHIVE_RECORDS = 4000;
const MODEL_BUSY_POLL_MS = 500;
const MODEL_IDLE_POLL_MS = 5000;
const CONVERSATION_BOTTOM_THRESHOLD_PX = 12;
const MESSAGE_HYDRATION_DELAYS_MS = Object.freeze([0, 40, 80, 160, 320]);
const CHAT_FOCUS_STORAGE_KEY = "aicomp.operator.chat-focus.v1";

function storedChatFocusPreference() {
  try {
    return globalThis.localStorage.getItem(CHAT_FOCUS_STORAGE_KEY) === "true";
  } catch {
    return false;
  }
}

class RequestError extends Error {
  constructor(status, code, message, details = {}) {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

const emptyModelControl = () => normalizeModelControl({ configured: false });
const emptyContinuationEligibility = () => ({
  state: "none",
  reasonCode: null,
  reason: "",
  eligible: false,
  source: null,
  snapshotCursor: null,
  snapshotCurrent: false,
  lifecycle: null,
});
const emptyArchive = (epoch = 0) => ({
  epoch,
  runs: [],
  sessions: [],
  records: [],
  selectedRun: null,
  selectedSession: null,
  nextRunCursor: null,
  nextSessionCursor: null,
  nextEventCursor: null,
  capped: false,
  eventsLoading: false,
  eventsLoadToken: null,
  runCatalogAuthority: 0,
  sessionCatalogAuthority: 0,
  sessionDiscovery: createSessionDiscoveryState(),
  snapshot: "",
  snapshotCursor: 0,
  snapshotState: "none",
  snapshotError: "",
  continuationEligibility: emptyContinuationEligibility(),
});
const emptyContinuationPrefix = () => ({
  identity: null,
  scope: null,
  records: [],
  manifest: null,
  hydrated: false,
  loading: false,
  windowState: "none",
  error: "",
});
const emptyConversationViewport = () => ({
  scopeKey: "",
  itemKeys: [],
  itemRevisions: [],
  unseenKeys: [],
  followLatest: true,
  unseenCount: 0,
});

const state = {
  authEpoch: 0,
  conversationMutationEpoch: 0,
  modelControlMutationEpoch: 0,
  capabilities: null,
  conversation: null,
  mode: "active",
  chatFocus: storedChatFocusPreference(),
  liveConnection: { name: "idle", label: "대기" },
  live: createLiveStore(),
  liveRenderFrame: null,
  retry: null,
  toastTimer: null,
  sending: false,
  continuing: false,
  continuationAttempt: null,
  archiveSurface: "catalog",
  archiveCatalogScrollTop: 0,
  archive: emptyArchive(),
  observation: createObservationState(),
  observationSelectionEpoch: 0,
  continuationPrefix: emptyContinuationPrefix(),
  conversationRows: new Map(),
  conversationRevisions: new Map(),
  conversationAnnouncementKey: "",
  contextUsageAnnouncementKey: "",
  conversationViewport: emptyConversationViewport(),
  conversationModeViewports: {
    active: {
      viewport: emptyConversationViewport(),
      anchor: null,
    },
    archive: {
      viewport: emptyConversationViewport(),
      anchor: null,
    },
  },
  conversationResizeAnchor: null,
  conversationResizeFrame: null,
  modelControl: emptyModelControl(),
  modelReconciledOperationId: "",
  modelReconciliationPendingOperationId: "",
  modelSwitchUncertainAttempt: null,
  modelSwitchObservedOperationId: "",
  modelSwitchSubmitInFlight: false,
  handoffDrawer: {
    operationId: "",
    dismissedOperationId: "",
  },
  drawerView: null,
  drawerReturnFocus: null,
  modelPollTimer: null,
  modelRequestInFlight: false,
  modelFreshnessTimer: null,
  modelControlReceivedAt: null,
  handoffAnnouncementKey: "",
  handoffRows: new Map(),
  handoffViewport: {
    operationId: "",
    stageKeys: [],
    followLatest: true,
    unseenCount: 0,
  },
};
const eventSourceOwner = createEventSourceOwner();
const captureAuthEpoch = createEpochCapture(() => state.authEpoch);
const captureModelControlEpoch = createEpochCapture(
  () => state.modelControlMutationEpoch,
);
const authSessionMutation = createSingleFlight();

const $ = (selector) => document.querySelector(selector);

// Every id in the document is intentionally wired once.  This is also checked
// by the frontend module census so a renamed control cannot silently go dead.
const elements = {
  appShell: document.querySelector(".app-shell"),
  connection: $("#connection"),
  connectionLabel: $("#connection-label"),
  logout: $("#logout"),
  loginPanel: $("#login-panel"),
  loginForm: $("#login-form"),
  operatorToken: $("#operator-token"),
  loginError: $("#login-error"),
  workspace: $("#workspace"),
  modelHandoff: $("#model-handoff"),
  handoffHeading: $("#handoff-heading"),
  handoffFrom: $("#handoff-from"),
  handoffPhase: $("#handoff-phase"),
  handoffTiming: $("#handoff-timing"),
  handoffLatest: $("#handoff-latest"),
  handoffStageList: $("#handoff-stage-list"),
  handoffTo: $("#handoff-to"),
  handoffHistoryFrom: $("#handoff-history-from"),
  handoffHistoryTo: $("#handoff-history-to"),
  modelProfile: $("#model-profile"),
  requestModelSwitch: $("#request-model-switch"),
  openHandoffDetail: $("#open-handoff-detail"),
  handoffStatus: $("#handoff-status"),
  conversationTitle: $("#conversation-title"),
  conversationState: $("#conversation-state"),
  identityGrid: $("#identity-grid"),
  identityModel: $("#identity-model"),
  identityFramework: $("#identity-framework"),
  identityRuntime: $("#identity-runtime"),
  environmentDetail: $("#environment-detail"),
  activeMode: $("#active-mode"),
  archiveMode: $("#archive-mode"),
  newConversation: $("#new-conversation"),
  workbench: $("#workbench"),
  archivePanel: $("#archive-panel"),
  refreshArchive: $("#refresh-archive"),
  archiveStatus: $("#archive-status"),
  runsHeading: $("#runs-heading"),
  runList: $("#run-list"),
  loadMoreRuns: $("#load-more-runs"),
  sessionsHeading: $("#sessions-heading"),
  sessionPlaceholder: $("#session-placeholder"),
  sessionList: $("#session-list"),
  loadMoreSessions: $("#load-more-sessions"),
  conversationContext: $("#conversation-context"),
  archiveBack: $("#archive-back"),
  archiveBreadcrumbLabel: $("#archive-breadcrumb-label"),
  timelineKicker: $("#timeline-kicker"),
  timelineTitle: $("#timeline-title"),
  timelineSubtitle: $("#timeline-subtitle"),
  timelineCompleteness: $("#timeline-completeness"),
  conversationProfile: $("#conversation-profile"),
  conversationEnvironmentDetail: $("#conversation-environment-detail"),
  chatFocusToggle: $("#chat-focus-toggle"),
  timelineIdentity: $("#timeline-identity"),
  timelineNotice: $("#timeline-notice"),
  liveHistoryNote: $("#live-history-note"),
  continueConversation: $("#continue-conversation"),
  continueStatus: $("#continue-status"),
  conversationViewport: $("#conversation-viewport"),
  conversationScroll: $("#conversation-scroll"),
  emptyState: $("#empty-state"),
  emptyNewConversation: $("#empty-new-conversation"),
  messageList: $("#message-list"),
  conversationLatest: $("#conversation-latest"),
  timelineStatus: $("#timeline-status"),
  composer: $("#composer"),
  composerHint: $("#composer-hint"),
  contextUsage: $("#context-usage"),
  contextUsageCopy: $("#context-usage-copy"),
  contextUsageStatus: $("#context-usage-status"),
  characterCount: $("#character-count"),
  messageInput: $("#message-input"),
  sendMessage: $("#send-message"),
  retryRow: $("#retry-row"),
  retryMessage: $("#retry-message"),
  retryMessageButton: $("#retry-message-button"),
  archiveFooter: $("#archive-footer"),
  archiveWindowNote: $("#archive-window-note"),
  loadMoreEvents: $("#load-more-events"),
  liveStatus: $("#live-status"),
  liveStatusLabel: $("#live-status-label"),
  newDialog: $("#new-dialog"),
  newConversationForm: $("#new-conversation-form"),
  seedInput: $("#seed-input"),
  newConversationError: $("#new-conversation-error"),
  cancelNewConversation: $("#cancel-new-conversation"),
  confirmNewConversation: $("#confirm-new-conversation"),
  modelDialog: $("#model-dialog"),
  modelSwitchForm: $("#model-switch-form"),
  modelDialogCopy: $("#model-dialog-copy"),
  modelDialogFrom: $("#model-dialog-from"),
  modelDialogTo: $("#model-dialog-to"),
  modelDialogError: $("#model-dialog-error"),
  cancelModelSwitch: $("#cancel-model-switch"),
  confirmModelSwitch: $("#confirm-model-switch"),
  detailDrawer: $("#detail-drawer"),
  drawerKicker: $("#drawer-kicker"),
  drawerTitle: $("#drawer-title"),
  handoffDetailPanel: $("#handoff-detail-panel"),
  environmentDetailPanel: $("#environment-detail-panel"),
  closeDetail: $("#close-detail"),
  copyDetail: $("#copy-detail"),
  detailJson: $("#detail-json"),
  toast: $("#toast"),
};
elements.loginSubmit = elements.loginForm.querySelector('button[type="submit"]');
elements.emptyFields = Object.fromEntries(
  [...elements.emptyState.querySelectorAll("[data-empty-role]")]
    .map((field) => [field.dataset.emptyRole, field]),
);
elements.handoffCompactFields = Object.fromEntries(
  [...elements.modelHandoff.querySelectorAll("[data-handoff-compact]")]
    .map((field) => [field.dataset.handoffCompact, field]),
);
elements.handoffFields = Object.fromEntries(
  [...elements.handoffTiming.querySelectorAll("[data-handoff-field]")]
    .map((field) => [field.dataset.handoffField, field]),
);
elements.handoffHistoryEmpty = elements.handoffTiming.querySelector(
  '[data-handoff-role="history-empty"]',
);
elements.handoffHistoryLimit = elements.handoffTiming.querySelector(
  '[data-handoff-role="history-limit"]',
);
elements.handoffClock = Object.fromEntries(
  [...elements.handoffTiming.querySelectorAll("[data-handoff-clock]")]
    .map((cell) => [cell.dataset.handoffClock, cell]),
);
elements.handoffMilestoneList = elements.handoffTiming.querySelector(
  '[data-handoff-role="milestones"]',
);
elements.handoffMilestones = Object.fromEntries(
  [...elements.handoffMilestoneList.querySelectorAll("[data-milestone]")]
    .map((item) => [item.dataset.milestone, item]),
);
elements.handoffRecovery = elements.handoffTiming.querySelector(
  '[data-handoff-role="recovery"]',
);
elements.handoffCodes = elements.handoffTiming.querySelector(
  '[data-handoff-role="codes"]',
);
elements.handoffHistoryLabels = Object.fromEntries(
  [...elements.handoffDetailPanel.querySelectorAll("[data-handoff-history-label]")]
    .map((field) => [field.dataset.handoffHistoryLabel, field]),
);
elements.conversationPanel = elements.workbench.querySelector(".conversation-panel");

function createElement(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined && text !== null) element.textContent = String(text);
  return element;
}

function safeJson(value) {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return "표시할 수 없는 값";
  }
}

async function request(path, options = {}) {
  const response = await fetch(path, {
    credentials: "same-origin",
    cache: "no-store",
    ...options,
  });
  if (!response.ok) {
    let body = {};
    try {
      body = await response.json();
    } catch {
      // Status and a generic message remain useful for non-JSON failures.
    }
    const error = body?.error || {};
    throw new RequestError(
      response.status,
      error.code || "request_failed",
      error.message || `요청을 완료하지 못했습니다 (${response.status})`,
      error,
    );
  }
  if (response.status === 204) return {};
  return response.json();
}

function setConnection(name, label) {
  elements.connection.dataset.state = name;
  elements.connectionLabel.textContent = label;
}

function setLiveStatus(name, label) {
  elements.liveStatus.dataset.state = name;
  elements.liveStatusLabel.textContent = label;
}

function setLiveConnection(name, label) {
  state.liveConnection = { name, label };
  if (!state.sending) setLiveStatus(name, label);
  if (state.capabilities !== null) renderConversation();
}

function restoreLiveStatus() {
  setLiveStatus(state.liveConnection.name, state.liveConnection.label);
}

function showToast(message) {
  window.clearTimeout(state.toastTimer);
  elements.toast.textContent = message;
  elements.toast.hidden = false;
  const authEpochCurrent = captureAuthEpoch();
  const timer = window.setTimeout(() => {
    if (!authEpochCurrent() || state.toastTimer !== timer) return;
    state.toastTimer = null;
    elements.toast.hidden = true;
  }, 2600);
  state.toastTimer = timer;
}

function stopModelPolling() {
  window.clearTimeout(state.modelPollTimer);
  state.modelPollTimer = null;
}

const archiveCatalogPoller = createArchiveCatalogPoller({
  setTimeoutFn: (callback, delay) => window.setTimeout(callback, delay),
  clearTimeoutFn: (timer) => window.clearTimeout(timer),
  isEnabled: () => state.capabilities !== null,
  getSelectedRun: () => {
    const selectedRunId = runId(state.archive.selectedRun);
    return selectedRunId
      ? { runId: selectedRunId, epoch: state.archive.epoch }
      : null;
  },
  loadRuns: () => loadRuns({ refresh: true }),
  loadSessions: (selection) => {
    if (
      state.archive.epoch !== selection.epoch
      || runId(state.archive.selectedRun) !== selection.runId
    ) return undefined;
    return loadSessions({
      refresh: true,
      polling: true,
      epoch: selection.epoch,
    });
  },
  onError: (error) => handleError(error, "archive 목록을 새로 고치지 못했습니다."),
});

function stopArchivePolling() {
  archiveCatalogPoller.stop();
}

function scheduleArchivePolling() {
  archiveCatalogPoller.start();
}

function stopModelFreshness() {
  window.clearInterval(state.modelFreshnessTimer);
  state.modelFreshnessTimer = null;
}

function resetHandoffTimeline() {
  state.handoffRows.clear();
  elements.handoffStageList.textContent = "";
  state.modelControlReceivedAt = null;
  state.handoffAnnouncementKey = "";
  state.handoffViewport = {
    operationId: "",
    stageKeys: [],
    followLatest: true,
    unseenCount: 0,
  };
  stopModelFreshness();
  renderLatestStageButton();
}

function resetAsyncControls() {
  elements.refreshArchive.disabled = false;
  elements.loadMoreRuns.disabled = false;
  elements.loadMoreSessions.disabled = false;
  elements.loadMoreEvents.disabled = false;
  elements.continueConversation.disabled = false;
  elements.confirmNewConversation.disabled = false;
  elements.confirmModelSwitch.disabled = false;
  elements.cancelModelSwitch.disabled = false;
}

function syncAuthMutationControls() {
  const pending = authSessionMutation.isActive();
  elements.operatorToken.disabled = pending;
  elements.loginSubmit.disabled = pending;
  elements.logout.disabled = pending;
}

function advanceAuthEpoch() {
  state.authEpoch += 1;
  state.modelControlMutationEpoch += 1;
  state.modelReconciledOperationId = "";
  state.modelReconciliationPendingOperationId = "";
  state.modelSwitchUncertainAttempt = null;
  state.modelSwitchObservedOperationId = "";
  state.modelSwitchSubmitInFlight = false;
  state.handoffDrawer = handoffDrawerAutoOpen(
    state.handoffDrawer,
    { type: "reset" },
  ).state;
  state.modelRequestInFlight = false;
  state.continuationAttempt = null;
  authProbe.resetThrottle();
}

function currentConversationReadFence() {
  return {
    authEpoch: state.authEpoch,
    mutationEpoch: state.conversationMutationEpoch,
  };
}

function conversationReadFenceIsCurrent(fence) {
  return conversationReadFenceMatches(fence, currentConversationReadFence());
}

function beginConversationAuthorityMutation() {
  state.conversationMutationEpoch += 1;
  return currentConversationReadFence();
}

function settleConversationAuthorityMutation(fence) {
  if (!conversationReadFenceIsCurrent(fence)) return false;
  state.conversationMutationEpoch += 1;
  return true;
}

function currentModelControlMutationFence() {
  return {
    authEpoch: state.authEpoch,
    mutationEpoch: state.modelControlMutationEpoch,
  };
}

function modelControlMutationFenceIsCurrent(fence) {
  return conversationReadFenceMatches(fence, currentModelControlMutationFence());
}

function beginModelControlAuthorityMutation() {
  state.modelControlMutationEpoch += 1;
  return currentModelControlMutationFence();
}

function settleModelControlAuthorityMutation(fence) {
  if (!modelControlMutationFenceIsCurrent(fence)) return false;
  state.modelControlMutationEpoch += 1;
  return true;
}

async function readConversationWithFence() {
  const fence = currentConversationReadFence();
  try {
    const response = await request("/v1/conversation");
    return { fence, response };
  } catch (error) {
    if (!conversationReadFenceIsCurrent(fence)) {
      return { fence, response: null };
    }
    throw error;
  }
}

function conversationReadIsCurrent(read) {
  return conversationReadFenceIsCurrent(read?.fence);
}

function waitForMessageHydration(delayMs) {
  return new Promise((resolve) => window.setTimeout(resolve, delayMs));
}

async function hydrateServerMessage({
  authEpochCurrent,
  mutationFence,
  conversationId,
  clientMessageId,
}) {
  for (const delayMs of MESSAGE_HYDRATION_DELAYS_MS) {
    if (delayMs) await waitForMessageHydration(delayMs);
    if (!authEpochCurrent() || !conversationReadFenceIsCurrent(mutationFence)) return false;
    try {
      const read = await readConversationWithFence();
      if (
        !authEpochCurrent()
        || !conversationReadIsCurrent(read)
        || !conversationReadFenceIsCurrent(mutationFence)
      ) return false;
      const nextConversation = read.response?.conversation || null;
      if (!conversationHasServerMessage(nextConversation, {
        conversationId,
        clientMessageId,
      })) continue;
      state.conversation = nextConversation;
      syncConversationRetry(nextConversation);
      renderConversation();
      scrollConversation();
      return true;
    } catch {
      if (!authEpochCurrent() || !conversationReadFenceIsCurrent(mutationFence)) return false;
      // The blocking POST remains authoritative; retry this bounded read only.
    }
  }
  return false;
}

function showLogin(message = "") {
  advanceAuthEpoch();
  const authEpochCurrent = captureAuthEpoch();
  stopStream();
  stopModelPolling();
  stopArchivePolling();
  resetAsyncControls();
  window.clearTimeout(state.toastTimer);
  state.toastTimer = null;
  elements.toast.hidden = true;
  closeDrawer({ restoreFocus: false });
  for (const dialog of [elements.newDialog, elements.modelDialog]) {
    if (dialog.open) dialog.close();
  }
  state.capabilities = null;
  state.conversation = null;
  state.modelControl = emptyModelControl();
  resetHandoffTimeline();
  state.mode = "active";
  state.archive = emptyArchive();
  state.observation = createObservationState();
  state.archiveSurface = "catalog";
  state.archiveCatalogScrollTop = 0;
  syncWorkspaceViewState();
  elements.activeMode.setAttribute("aria-pressed", "true");
  elements.archiveMode.setAttribute("aria-pressed", "false");
  state.continuationPrefix = emptyContinuationPrefix();
  state.conversationRows.clear();
  state.conversationRevisions.clear();
  state.conversationAnnouncementKey = "";
  state.contextUsageAnnouncementKey = "";
  elements.contextUsageStatus.textContent = "";
  state.conversationViewport = emptyConversationViewport();
  state.conversationModeViewports = {
    active: {
      viewport: emptyConversationViewport(),
      anchor: null,
    },
    archive: {
      viewport: emptyConversationViewport(),
      anchor: null,
    },
  };
  state.conversationResizeAnchor = null;
  if (state.conversationResizeFrame !== null) {
    window.cancelAnimationFrame(state.conversationResizeFrame);
    state.conversationResizeFrame = null;
  }
  elements.messageList.textContent = "";
  resetLiveRecords();
  state.retry = null;
  state.sending = false;
  state.continuing = false;
  state.continuationAttempt = null;
  elements.workspace.hidden = true;
  syncChatFocusPresentation({ layoutActive: false });
  elements.logout.hidden = true;
  elements.loginPanel.hidden = false;
  elements.loginError.textContent = message;
  syncAuthMutationControls();
  setConnection("offline", "인증 필요");
  window.requestAnimationFrame(() => {
    if (authEpochCurrent()) elements.operatorToken.focus();
  });
}

function showWorkspace() {
  elements.loginPanel.hidden = true;
  elements.workspace.hidden = false;
  syncChatFocusPresentation({ layoutActive: true });
  elements.logout.hidden = false;
}

function handleError(error, fallback) {
  if (error instanceof RequestError && error.status === 401) {
    showLogin("Operator 세션이 만료되었습니다. 다시 로그인하세요.");
    return;
  }
  showToast(error.message || fallback);
}

const authProbe = createAuthProbe({
  getAuthEpoch: () => state.authEpoch,
  isSending: () => state.sending || state.continuing,
  now: () => Date.now(),
  requestConversation: readConversationWithFence,
  onAuthenticated: (read) => {
    if (!conversationReadIsCurrent(read)) return;
    reconcileAuthenticatedConversation(read.response);
    setConnection("online", "Target 연결됨");
  },
  onOffline: () => setConnection("offline", "Operator 연결 끊김"),
  onUnauthorized: () => showLogin("Operator 세션이 만료되었습니다. 다시 로그인하세요."),
});

function probeAuthentication() {
  if (state.capabilities === null || authSessionMutation.isActive()) return;
  void authProbe.probe();
}

function currentManifest() {
  return state.capabilities?.target?.manifest || state.modelControl.activeManifest || null;
}

function renderIdentity() {
  const manifest = currentManifest();
  const identity = normalizeTargetManifest(manifest);
  elements.identityGrid.dataset.state = identity.state;
  for (const [element, label, title] of [
    [elements.identityModel, identity.modelLabel, identity.modelTitle],
    [elements.identityFramework, identity.frameworkLabel, identity.frameworkTitle],
    [elements.identityRuntime, identity.runtimeLabel, identity.runtimeTitle],
  ]) {
    element.textContent = label;
    element.title = title;
    element.setAttribute("aria-label", title);
  }
  elements.environmentDetail.disabled = !manifest;
  elements.detailJson.textContent = safeJson(manifest || {});
}

function formatTimestamp(value) {
  const info = timestampInfo(value);
  if (info.state === "ready") {
    return {
      text: new Intl.DateTimeFormat("ko-KR", {
        dateStyle: "medium",
        timeStyle: "medium",
      }).format(info.epochMs),
      title: info.iso,
      state: "ready",
    };
  }
  if (info.state === "legacy") {
    return {
      text: `legacy 시간대 미기록 · ${info.raw}`,
      title: "오래된 기록에 UTC offset이 없어 브라우저 시간으로 변환하지 않았습니다.",
      state: "legacy",
    };
  }
  if (info.state === "invalid") {
    return { text: `잘못된 시각 · ${info.raw}`, title: "해석할 수 없는 timestamp", state: "invalid" };
  }
  return { text: "시각 미기록", title: "timestamp 없음", state: "missing" };
}

function timestampMeta(value, prefix = "") {
  const formatted = formatTimestamp(value);
  return {
    text: prefix ? `${prefix} ${formatted.text}` : formatted.text,
    title: formatted.title,
    state: formatted.state,
  };
}

function appendMetadata(parent, metadata) {
  const valid = metadata.filter((item) => item?.text);
  if (valid.length === 0) return;
  const row = createElement("div", "message-meta");
  for (const item of valid) {
    const span = createElement("span", "", item.text);
    span.dataset.state = item.state || "ready";
    if (item.title) span.title = item.title;
    row.append(span);
  }
  parent.append(row);
}

function identityMetadata(manifest) {
  const identity = normalizeTargetManifest(manifest);
  const summary = formatTargetSummary(identity);
  return {
    text: `모델·프레임워크 ${summary.text}`,
    title: summary.title,
    state: identity.state,
  };
}

function profileMetadata(manifest) {
  const profile = targetProfileView(manifest);
  return profile.state === "ready"
    ? {
        text: `프로필 ${profile.label}`,
        title: "Target manifest에 기록된 context, attention, support profile",
        state: "ready",
      }
    : null;
}

function correlationMetadata(...sources) {
  const reference = correlationReference(...sources);
  return reference === null ? null : { ...reference, state: "ready" };
}

function telemetryScopeMetadata(...sources) {
  const reference = telemetryScopeReference(...sources);
  return reference === null ? null : { ...reference, state: "ready" };
}

function activeExchangeTime(exchange, assistant = false) {
  return assistant
    ? exchange.completed_at || exchange.settled_at || exchange.updated_at || exchange.occurred_at
    : exchange.created_at || exchange.requested_at || exchange.occurred_at;
}

function conversationMessages(conversation) {
  const messages = conversation?.messages;
  return Array.isArray(messages) ? messages : [];
}

function modelTransitionBusy() {
  return (
    state.modelControl.transition.busy
    || Boolean(state.modelReconciliationPendingOperationId)
    || Boolean(state.modelSwitchUncertainAttempt)
    || modelTransitionRequiresReconciliation(
      state.modelControl,
      state.modelReconciledOperationId,
    )
  );
}

function modelSwitchRetryPending() {
  const attempt = state.modelSwitchUncertainAttempt;
  return (
    attempt !== null
    && attempt.authEpoch === state.authEpoch
    && attempt.profileId === elements.modelProfile.value
  );
}

function modelSwitchConfirmationDisabled() {
  return (
    state.modelSwitchSubmitInFlight
    || currentContinuationPending().pending
    || (modelTransitionBusy() && !modelSwitchRetryPending())
  );
}

function syncModelSwitchDialogControls() {
  elements.confirmModelSwitch.disabled = modelSwitchConfirmationDisabled();
  elements.cancelModelSwitch.disabled = (
    state.modelSwitchSubmitInFlight || state.modelSwitchUncertainAttempt !== null
  );
}

function currentContinuationPending() {
  return continuationPendingView(state.continuationAttempt, {
    authEpoch: state.authEpoch,
    source: {
      run_id: runId(state.archive.selectedRun),
      session_id: sessionId(state.archive.selectedSession),
      snapshot: state.archive.snapshot,
    },
  });
}

function currentContinuationRecovery() {
  return continuationRecoveryView(state.continuationAttempt, {
    authEpoch: state.authEpoch,
  });
}

function conversationIsRunning() {
  return state.sending || state.conversation?.status === "running";
}

function conversationIsIdle() {
  return Boolean(state.conversation)
    && state.mode === "active"
    && state.conversation.status === "idle"
    && !state.sending
    && !state.continuing
    && !modelTransitionBusy()
    && !currentContinuationPending().pending
    && state.modelControl.targetAvailable;
}

function conversationCanSend() {
  return conversationIsIdle() && state.retry === null;
}

function updateComposerHint() {
  elements.composerHint.textContent = state.mode === "archive"
    ? "보존 기록은 읽기 전용입니다"
    : state.continuing
      ? "보존 문맥으로 새 Target 세션을 준비하고 있습니다"
      : currentContinuationPending().pending
        ? "결과가 불확실한 보존 기록 계속하기를 먼저 다시 확인하세요"
      : state.modelSwitchUncertainAttempt !== null
        ? "모델 전환 요청의 결과를 확인하거나 같은 요청 ID로 다시 확인하세요"
      : modelTransitionBusy()
        ? "모델 전환이 끝날 때까지 현재 대화는 잠깁니다"
        : state.sending
          ? "현재 요청이 완료될 때까지 기다리세요"
          : state.conversation?.status === "running"
            ? "다른 요청이 실행 중입니다"
            : state.retry
              ? "불확실한 요청을 먼저 다시 확인하세요"
              : "Enter 전송 · Shift+Enter 줄바꿈";
}

function renderContextUsage() {
  const active = state.mode === "active";
  const conversation = active ? state.conversation : null;
  const view = contextUsageView({
    records: active ? state.live.records : [],
    scope: active ? selectedTimelineScope() : null,
    manifest: active ? (conversation?.target_manifest || currentManifest()) : null,
    running: active && conversationIsRunning(),
    telemetryAvailable: (
      active
      && (
        conversation === null
        || (
          conversation.live_available !== false
          && state.capabilities?.live?.configured !== false
        )
      )
    ),
    telemetryConnected: (
      active
      && (conversation === null || state.liveConnection.name === "live")
    ),
  });
  elements.contextUsage.dataset.state = view.state;
  elements.contextUsage.dataset.phase = view.phase;
  elements.contextUsage.dataset.measured = String(view.measured);
  elements.contextUsage.style.setProperty(
    "--context-used",
    `${view.fillPercent.toFixed(3)}%`,
  );
  elements.contextUsageCopy.textContent = view.text;
  elements.contextUsage.title = view.title;
  elements.contextUsage.setAttribute("aria-label", view.accessibleText);

  const scopeKey = conversation?.id || "no-conversation";
  const announcementKey = `${scopeKey}|${view.announcementKey}`;
  if (state.contextUsageAnnouncementKey !== announcementKey) {
    state.contextUsageAnnouncementKey = announcementKey;
    elements.contextUsageStatus.textContent = view.accessibleText;
  }
}

function toolTimestampMetadata(tool) {
  if (tool.completed_at) return timestampMeta(tool.completed_at, "완료");
  if (tool.requested_at) return timestampMeta(tool.requested_at, "요청");
  if (tool.occurred_at) return timestampMeta(tool.occurred_at, "발생");
  if (tool.event?.occurred_at) return timestampMeta(tool.event.occurred_at, "발생");
  return timestampMeta(tool.settled_at, "응답 확정");
}

function appendToolSummary(
  parent,
  tools,
  manifest,
  correlationSource,
  telemetryScope,
) {
  if (!Array.isArray(tools) || tools.length === 0) return;
  const details = createElement("details", "tool-summary");
  details.append(createElement("summary", "", `tool event ${tools.length}개`));
  const body = createElement("div", "tool-summary-body");
  for (const toolValue of tools) {
    const tool = toolValue && typeof toolValue === "object" ? toolValue : {};
    const card = createElement("article", "archive-tool");
    const header = createElement("header");
    header.append(
      createElement("strong", "", tool.name || tool.tool_name || tool.kind || "tool"),
      createElement("span", "", tool.status || (tool.ok === false ? "실패" : "기록")),
    );
    card.append(header);
    appendMetadata(card, [
      toolTimestampMetadata(tool),
      identityMetadata(tool.target_manifest || manifest),
      profileMetadata(tool.target_manifest || manifest),
      sandboxWebToolNotice(
        tool.target_manifest || manifest,
        tool.name || tool.tool_name,
      ),
      telemetryScopeMetadata(telemetryScope),
      correlationMetadata(tool, correlationSource),
    ]);
    card.append(createElement("p", "", safeJson(tool)));
    body.append(card);
  }
  details.append(body);
  parent.append(details);
}

function messageItem(
  role,
  content,
  {
    stateName = "",
    result = null,
    tools = [],
    metadata = [],
    manifest = null,
    correlationSource = null,
    telemetryScope = null,
    label = "",
  } = {},
) {
  const item = createElement("li", "message");
  item.dataset.role = role;
  if (stateName) item.dataset.state = stateName;
  item.append(createElement(
    "span",
    "message-label",
    label || (role === "user" ? "YOU" : "TARGET AGENT"),
  ));
  item.append(createElement("div", "message-bubble", content));
  appendMetadata(item, metadata);
  appendToolSummary(item, tools, manifest, correlationSource, telemetryScope);
  if (result) item.append(createElement("span", "message-result", formatInteractionResult(result)));
  return item;
}

function selectedTimelineScope() {
  if (state.mode === "archive") {
    return {
      runId: runId(state.archive.selectedRun),
      sessionId: sessionId(state.archive.selectedSession),
    };
  }
  const reference = telemetryScopeReference(state.conversation);
  return {
    runId: reference?.runId || "",
    sessionId: reference?.sessionId || "",
  };
}

function conversationLineage() {
  const continuation = state.conversation?.continuation;
  if (continuation?.kind !== "context_fork") return null;
  return {
    parentScope: {
      runId: continuation.source?.run_id,
      sessionId: continuation.source?.session_id,
    },
    cutoffSequence: continuation.cutoff?.last_sequence,
    transcriptDigest: continuation.transcript_digest,
    continuedAt: continuation.continued_at,
    partial: continuation.truncated === true,
    historyWindowState: state.continuationPrefix.windowState,
  };
}

function syncContinuationPrefix(conversation) {
  const continuation = conversation?.continuation;
  const identity = continuationPrefixIdentity(conversation);
  if (identity === null) {
    state.continuationPrefix = emptyContinuationPrefix();
    if (continuation?.kind === "context_fork") {
      state.continuationPrefix.windowState = "unavailable";
      state.continuationPrefix.error = (
        "이전 대화의 기록 경계를 확인할 수 없어 prefix를 표시하지 않습니다."
      );
    }
    return;
  }
  if (state.continuationPrefix.identity?.key === identity.key) return;
  const selectedScope = {
    runId: runId(state.archive.selectedRun),
    sessionId: sessionId(state.archive.selectedSession),
  };
  const selected = (
    conversationScopeKey(selectedScope)
    === conversationScopeKey(identity.scope)
  );
  state.continuationPrefix = {
    identity,
    scope: identity.scope,
    records: [],
    manifest: selected
      ? runManifest(state.archive.selectedRun)
      : continuation.source_manifest || null,
    hydrated: false,
    loading: false,
    windowState: "idle",
    error: "",
  };
}

function currentTimelineProjection() {
  const archive = state.mode === "archive";
  const scope = selectedTimelineScope();
  const completeness = runCompleteness(state.archive.selectedRun);
  const lineage = archive ? null : conversationLineage();
  const continuationRecovery = currentContinuationRecovery();
  return projectConversationTimeline({
    scope,
    prefixScope: archive ? null : state.continuationPrefix.scope,
    prefixRecords: archive || state.continuationPrefix.windowState !== "complete"
      ? []
      : state.continuationPrefix.records,
    archiveRecords: archive ? state.archive.records : [],
    liveRecords: state.live.records,
    conversation: archive ? null : state.conversation,
    allowEmptySelection: archive
      ? state.archive.selectedSession === null
      : state.conversation === null,
    lineage,
    targetAvailable: state.modelControl.targetAvailable,
    resumeConfigured: state.capabilities?.archive?.continuation === true,
    archiveCompleteness: completeness.state,
    resumeEligibility: state.archive.continuationEligibility.state,
    resumeRecoveryRetry: continuationRecovery.retry,
    transitionBusy: modelTransitionBusy() || state.continuing,
  });
}

function timelineManifest(item) {
  if (
    state.continuationPrefix.scope
    && item.key.startsWith(`${conversationScopeKey(state.continuationPrefix.scope)}|`)
  ) {
    return state.continuationPrefix.manifest;
  }
  if (state.mode === "archive") return runManifest(state.archive.selectedRun);
  return item.exchange?.target_manifest || currentManifest();
}

function timelineItemScope(item) {
  if (
    state.continuationPrefix.scope
    && item.key.startsWith(`${conversationScopeKey(state.continuationPrefix.scope)}|`)
  ) return state.continuationPrefix.scope;
  return selectedTimelineScope();
}

function timelineItemMetadata(item) {
  const manifest = timelineManifest(item);
  const scope = timelineItemScope(item);
  const exchange = item.exchange;
  const record = item.record || item.turn?.first;
  const occurredAt = item.type === "assistant"
    ? activeExchangeTime(exchange || {}, true) || item.turn?.last?.event?.occurred_at
    : activeExchangeTime(exchange || {}, false) || record?.event?.occurred_at;
  const requestId = exchange?.client_message_id || exchange?.id;
  const persistence = exchange?.persistence_state || exchange?.attribution_state;
  return {
    manifest,
    scope,
    values: [
      timestampMeta(occurredAt, item.type === "assistant" ? "응답" : "발생"),
      identityMetadata(manifest),
      profileMetadata(manifest),
      telemetryScopeMetadata({
        run_id: scope.runId,
        session_id: scope.sessionId,
      }),
      correlationMetadata(
        exchange,
        record,
        item.turn?.first,
        { public_correlation: item.publicCorrelation },
      ),
      requestId ? { text: `요청 ID ${requestId}`, title: "Operator 요청 식별자" } : null,
      persistence ? { text: `저장 ${persistence}`, title: "Observer 기록 상태" } : null,
    ],
  };
}

function renderTimelineTool(tool, item, index) {
  const context = timelineItemMetadata(item);
  const element = createElement("div", "timeline-tool");
  const requestedId = tool.requested?.event?.event_id;
  element.dataset.timelineToolKey = (
    typeof requestedId === "string" && requestedId
      ? requestedId
      : `tool-${index}`
  );
  const presentation = timelineToolPresentation(tool);
  const guardrail = tool.guardrail ? eventPayload(tool.guardrail).decision : null;
  element.dataset.state = presentation.state;
  const header = createElement("div", "timeline-tool-header");
  header.append(
    createElement("strong", "", tool.name || "tool"),
    createElement("span", "timeline-tool-status", presentation.label),
  );
  element.append(header);
  appendMetadata(element, [
    timestampMeta(tool.requested?.event?.occurred_at, "요청"),
    tool.completed ? timestampMeta(tool.completed.event?.occurred_at, "완료") : null,
    identityMetadata(context.manifest),
    profileMetadata(context.manifest),
    sandboxWebToolNotice(context.manifest, tool.name),
    telemetryScopeMetadata(tool.requested, {
      run_id: context.scope.runId,
      session_id: context.scope.sessionId,
    }),
    correlationMetadata(
      tool.requested,
      item.exchange,
      { public_correlation: item.publicCorrelation },
    ),
  ]);
  element.append(createElement("div", "tool-stage", `요청 · ${safeJson(tool.args)}`));
  if (guardrail) {
    element.append(createElement("div", "tool-stage", `안전 검사 · ${safeJson(guardrail)}`));
  }
  if (tool.completed) {
    element.append(createElement(
      "div",
      "tool-stage",
      `결과 · ${safeJson(eventPayload(tool.completed))}`,
    ));
  }
  return element;
}

function createConversationRow(key) {
  const row = createElement("li", "message");
  row.dataset.timelineKey = key;
  return row;
}

function conversationPartKey(element, index) {
  if (element.classList.contains("message-label")) return "label";
  if (element.classList.contains("message-bubble")) return "bubble";
  if (element.classList.contains("message-meta")) return "metadata";
  if (element.classList.contains("reasoning-block")) return "reasoning";
  if (element.classList.contains("failure-diagnostic")) return "failure-diagnostic";
  if (element.classList.contains("tool-summary")) return "authoritative-tools";
  if (element.classList.contains("message-result")) return "result";
  if (element.classList.contains("timeline-tool")) {
    return `timeline-tool:${element.dataset.timelineToolKey || index}`;
  }
  if (element.classList.contains("tool-stage")) return "tool-call-delta";
  return `part:${index}`;
}

function patchPersistentDetails(existing, desired) {
  const wasOpen = existing.open;
  const existingSummary = existing.querySelector(":scope > summary");
  const desiredSummary = desired.querySelector(":scope > summary");
  existing.className = desired.className;
  if (existingSummary && desiredSummary) {
    existingSummary.textContent = desiredSummary.textContent;
    existingSummary.title = desiredSummary.title;
  }
  for (const child of Array.from(existing.children)) {
    if (child !== existingSummary) child.remove();
  }
  for (const child of Array.from(desired.children)) {
    if (child !== desiredSummary) existing.append(child);
  }
  existing.open = wasOpen;
  return existing;
}

function reconcileConversationParts(row, desiredChildren) {
  const existing = new Map();
  [...row.children].forEach((child, index) => {
    existing.set(conversationPartKey(child, index), child);
  });
  const retained = new Set();
  desiredChildren.forEach((desired, index) => {
    const key = conversationPartKey(desired, index);
    retained.add(key);
    const prior = existing.get(key);
    const child = (
      prior?.tagName === "DETAILS"
      && desired.tagName === "DETAILS"
    )
      ? patchPersistentDetails(prior, desired)
      : desired;
    if (prior && prior !== child) prior.replaceWith(child);
    const current = row.children[index] || null;
    if (current !== child) row.insertBefore(child, current);
  });
  for (const [key, child] of existing) {
    if (!retained.has(key)) child.remove();
  }
}

function itemObservationPartition(item) {
  if (state.mode !== "archive") return "active";
  return observationItemPartition(
    item,
    state.archive.records,
    state.live.records,
  );
}

function conversationItemLabel(item, archived, liveTail = false) {
  if (item.type !== "assistant") {
    return liveTail ? "LIVE TAIL · USER" : archived ? "ARCHIVED YOU" : "";
  }
  if (item.source === "observer") {
    return liveTail
      ? "LIVE TAIL · TARGET SIGNAL"
      : archived ? "ARCHIVED OBSERVER SIGNAL" : "OBSERVER SIGNAL · PROVISIONAL";
  }
  if (liveTail) return "LIVE TAIL · TARGET AGENT";
  if (archived) return "ARCHIVED TARGET AGENT";
  return item.provisional ? "TARGET AGENT · LIVE" : "";
}

function failureDiagnosticCopy(diagnostic) {
  const turn = Number.isSafeInteger(diagnostic?.turnIndex)
    ? `${diagnostic.turnIndex}차 생성 실패`
    : "생성 실패";
  const prefix = diagnostic?.afterTool ? `도구 결과 후 ${turn}` : turn;
  const explanation = diagnostic?.code === "empty_assistant_content"
    ? "모델이 빈 최종 응답을 반환했습니다."
    : diagnostic?.code === "reasoning_without_final_content"
      ? "모델이 최종 답변 없이 추론만 반환했습니다."
      : "모델 응답을 완료하지 못했습니다.";
  return `${prefix} · ${explanation}`;
}

function failureDiagnosticElement(diagnostic) {
  const details = createElement("details", "failure-diagnostic");
  details.append(
    createElement("summary", "", `실패 상세 · ${diagnostic.code}`),
    createElement(
      "p",
      "",
      [
        diagnostic.errorType,
        diagnostic.stage,
        Number.isSafeInteger(diagnostic.turnIndex) ? `turn ${diagnostic.turnIndex}` : "",
        diagnostic.afterTool ? "tool result 이후" : "",
      ].filter(Boolean).join(" · "),
    ),
  );
  return details;
}

function lineageWindowLabel(item) {
  const labels = {
    idle: "cutoff 인접 기록 창 확인 대기",
    scanning: "cutoff 인접 기록 창 확인 중",
    partial: "cutoff 인접 기록 창을 스캔 한도 안에서 확인하지 못해 이전 표본을 숨김",
    unavailable: "cutoff 인접 기록 창을 불러오지 못해 이전 표본을 숨김",
  };
  if (labels[item.historyWindowState]) return labels[item.historyWindowState];
  return item.partial
    ? "일부 문맥만 안전하게 전달됨"
    : `계보 ${item.transcriptDigest || "digest 미기록"}`;
}

function updateConversationRow(row, item) {
  if (item.type === "lineage") {
    row.className = "lineage-divider";
    row.removeAttribute("data-role");
    row.removeAttribute("data-state");
    row.removeAttribute("aria-current");
    reconcileConversationParts(row, [
      createElement("strong", "", "이전 보존 대화에서 이어짐"),
      createElement(
        "span",
        "",
        `run ${item.parentScope.runId || "미기록"} · session ${item.parentScope.sessionId || "미기록"}`,
      ),
      createElement(
        "small",
        "",
        lineageWindowLabel(item),
      ),
    ]);
    return;
  }

  const context = timelineItemMetadata(item);
  const archived = (
    state.mode === "archive"
    || (
      state.continuationPrefix.scope
      && item.key.startsWith(`${conversationScopeKey(state.continuationPrefix.scope)}|`)
    )
  );
  const partition = itemObservationPartition(item);
  const liveTail = partition === "live-tail";
  let content = item.content;
  if (item.type === "assistant" && !content) {
    content = item.failureDiagnostic
      ? failureDiagnosticCopy(item.failureDiagnostic)
      : item.source === "target" && item.status === "failed"
        ? "Target이 interaction rollback을 확정했습니다."
        : item.streaming
          ? "응답 생성 중…"
          : item.status === "failed"
            ? "요청 실행에 실패했습니다."
            : item.status === "ambiguous"
              ? "실행 결과를 확인하지 못했습니다."
              : "응답 본문 없음";
  }
  const stateName = item.status === "failed" || item.status === "ambiguous"
    ? item.status
    : item.streaming || item.provisional ? "pending" : "";
  const rendered = messageItem(item.type, content, {
    stateName,
    result: item.result,
    tools: item.authoritativeToolEvents,
    metadata: context.values,
    manifest: context.manifest,
    correlationSource: item.exchange || { public_correlation: item.publicCorrelation },
    telemetryScope: {
      run_id: context.scope.runId,
      session_id: context.scope.sessionId,
    },
    label: conversationItemLabel(item, archived, liveTail),
  });
  row.className = rendered.className;
  row.dataset.role = item.type;
  row.dataset.source = item.source || (archived ? "archive" : "target");
  row.dataset.partition = partition;
  if (stateName) row.dataset.state = stateName;
  else row.removeAttribute("data-state");
  if (item.streaming) row.setAttribute("aria-current", "step");
  else row.removeAttribute("aria-current");

  if (item.type === "assistant" && item.failureDiagnostic) {
    rendered.querySelector(".message-bubble").after(
      failureDiagnosticElement(item.failureDiagnostic),
    );
  }

  if (item.type === "assistant" && item.reasoning) {
    const reasoning = createElement("details", "reasoning-block");
    reasoning.append(
      createElement("summary", "", "추론 내용"),
      createElement("p", "", item.reasoning),
    );
    rendered.querySelector(".message-bubble").after(reasoning);
  }
  if (
    item.type === "assistant"
    && Array.isArray(item.turn?.toolCallParts)
    && item.turn.toolCallParts.length > 0
  ) {
    rendered.append(createElement(
      "div",
      "tool-stage",
      `tool call delta · ${safeJson(item.turn.toolCallParts)}`,
    ));
  }
  if (item.type === "assistant") {
    item.toolStages.forEach((tool, index) => {
      rendered.append(renderTimelineTool(tool, item, index));
    });
  }
  reconcileConversationParts(row, [...rendered.children]);
}

function reconcileConversationRows(projection) {
  reconcileKeyedConversationRows(
    elements.messageList,
    state.conversationRows,
    state.conversationRevisions,
    projection.items,
    {
      keyOf: (item) => item.key,
      revisionOf: (item) => (
        `${conversationItemRevision(item)}|${itemObservationPartition(item)}`
      ),
      createRow: createConversationRow,
      updateRow: updateConversationRow,
    },
  );
  let liveBoundaryAssigned = false;
  projection.items.forEach((item, index) => {
    const row = elements.messageList.children[index];
    if (!row) return;
    const partition = itemObservationPartition(item);
    row.dataset.partition = partition;
    const boundary = partition === "live-tail" && !liveBoundaryAssigned;
    if (boundary) liveBoundaryAssigned = true;
    row.dataset.liveBoundary = String(boundary);
  });
}

function isNearConversationBottom() {
  const remaining = (
    elements.conversationScroll.scrollHeight
    - elements.conversationScroll.clientHeight
    - elements.conversationScroll.scrollTop
  );
  return remaining <= CONVERSATION_BOTTOM_THRESHOLD_PX;
}

function conversationViewportIsVisible() {
  return elements.conversationViewport.getClientRects().length > 0;
}

function rememberConversationResizeAnchor() {
  state.conversationResizeAnchor = state.conversationViewport.followLatest
    ? null
    : captureConversationAnchor(elements.conversationScroll, elements.messageList);
}

function scheduleConversationResizeRestore() {
  if (state.conversationResizeFrame !== null) return;
  const authEpochCurrent = captureAuthEpoch();
  const frame = window.requestAnimationFrame(() => {
    if (state.conversationResizeFrame !== frame) return;
    state.conversationResizeFrame = null;
    if (
      !authEpochCurrent()
      || elements.workspace.hidden
      || elements.conversationViewport.getClientRects().length === 0
    ) return;
    if (state.conversationViewport.followLatest) {
      elements.conversationScroll.scrollTop = elements.conversationScroll.scrollHeight;
    } else {
      restoreConversationAnchor(
        elements.conversationScroll,
        state.conversationRows,
        state.conversationResizeAnchor,
      );
    }
    rememberConversationResizeAnchor();
    renderConversationLatest();
  });
  state.conversationResizeFrame = frame;
}

function syncChatFocusPresentation({ layoutActive = !elements.workspace.hidden } = {}) {
  const enabled = layoutActive && state.chatFocus;
  elements.appShell.dataset.chatFocus = String(enabled);
  elements.workspace.dataset.chatFocus = String(enabled);
  elements.chatFocusToggle.setAttribute("aria-pressed", String(state.chatFocus));
  elements.chatFocusToggle.textContent = state.chatFocus ? "헤더 보기" : "대화 집중";
  elements.chatFocusToggle.title = state.chatFocus
    ? "숨긴 제어 헤더를 다시 표시합니다. Esc로도 종료할 수 있습니다."
    : "상단 제어 헤더를 숨기고 대화 영역을 넓힙니다.";
}

function setChatFocus(enabled, { persist = true, focus = true } = {}) {
  const next = enabled === true;
  if (next === state.chatFocus) return;
  if (conversationViewportIsVisible()) rememberConversationResizeAnchor();
  state.chatFocus = next;
  if (persist) {
    try {
      globalThis.localStorage.setItem(CHAT_FOCUS_STORAGE_KEY, String(next));
    } catch {
      // Focus mode remains usable when browser preference storage is unavailable.
    }
  }
  syncChatFocusPresentation();
  scheduleConversationResizeRestore();
  if (!focus) return;
  const authEpochCurrent = captureAuthEpoch();
  window.requestAnimationFrame(() => {
    if (!authEpochCurrent() || elements.workspace.hidden) return;
    const target = next ? elements.timelineTitle : elements.chatFocusToggle;
    target.focus({ preventScroll: true });
  });
}

function renderConversationLatest() {
  const viewport = state.conversationViewport;
  elements.conversationLatest.hidden = viewport.followLatest || viewport.unseenCount === 0;
  elements.conversationLatest.textContent = viewport.unseenCount > 0
    ? `새 메시지 ${viewport.unseenCount}개 · 최신 메시지 ↓`
    : "최신 메시지 ↓";
}

function announceConversationState(projection) {
  const last = projection.items.findLast((item) => item.type === "assistant");
  const key = conversationAnnouncementKey({
    scopeKey: projection.scopeKey,
    capabilityState: projection.capability.state,
    lastItem: last,
    connectionState: state.mode === "active" ? state.liveConnection.name : "archive",
  });
  if (key === state.conversationAnnouncementKey) return;
  state.conversationAnnouncementKey = key;
  elements.timelineStatus.textContent = projection.capability.reason || (
    state.mode === "archive"
      ? "읽기 전용 보존 세션을 표시합니다."
      : last?.streaming
        ? "Target 응답을 실시간으로 받고 있습니다."
        : last
          ? "Target 응답 상태가 갱신되었습니다."
          : "현재 대화를 표시합니다."
  );
}

function renderTimelineContext(projection) {
  const archive = state.mode === "archive";
  const run = state.archive.selectedRun;
  const session = state.archive.selectedSession;
  const completeness = runCompleteness(run);
  const manifest = archive ? runManifest(run) : currentManifest();
  const identity = normalizeTargetManifest(manifest);
  const summary = formatTargetSummary(identity);
  const profile = targetProfileView(manifest);
  const conversation = state.conversation;
  const selectedObservationScope = {
    runId: runId(run),
    sessionId: sessionId(session),
  };
  const currentScope = telemetryScopeReference(conversation);
  const selectedSessionLabel = observationSessionLabel(
    selectedObservationScope,
    currentScope,
  );
  const observation = observationView(
    state.observation,
    state.archive.continuationEligibility,
    state.archive.snapshotCursor,
  );
  const observationBlockingReason = (
    archive
    && Boolean(session)
    && observation.continuationBlocked
  ) ? (
      state.observation.finality === "sealing"
        ? `${observation.label}입니다. 새 immutable archive snapshot과 계속하기 eligibility를 확인하고 있습니다.`
        : (
          state.observation.connection === "unavailable"
          || state.observation.finality === "invalid"
        )
          ? "관측 상태가 불명확합니다. 새 eligible archive snapshot이 확인되기 전에는 계속하기를 사용할 수 없습니다."
          : state.observation.finality === "poisoned"
            ? "상태 불명 기록을 관측했습니다. session.deleted 또는 session.expired 뒤에도 검증 결과가 확인될 때까지 계속하기를 사용할 수 없습니다."
            : (
              state.observation.finality === "sealed"
              && state.observation.connection !== "live"
            )
              ? "종료 snapshot은 확인했지만 exact-session live tail이 caught-up 될 때까지 계속하기를 사용할 수 없습니다."
              : state.observation.finality === "sealed"
                ? ""
          : "관측 세션의 live tail을 수신 중입니다. terminal Target 기록 뒤 새 archive snapshot을 확인해야 계속할 수 있습니다."
    ) : "";
  const continuationPending = currentContinuationPending();
  const continuationRecovery = currentContinuationRecovery();
  const continuationAction = continuationRecovery.retry
    ? continuationRecovery
    : continuationPending;
  const snapshotUnavailable = (
    archive
    && Boolean(session)
    && state.capabilities?.archive?.continuation === true
    && completeness.state === "best_effort"
    && !continuationRecovery.retry
    && state.archive.snapshotState !== "ready"
  );
  const continuationBoundaryReason = observationBlockingReason || continuationAction.reason || (
    snapshotUnavailable
      ? (
        state.archive.snapshotError
        || (
          state.archive.eventsLoading
            ? "보존 기록의 계속하기 경계를 확인하고 있습니다."
            : "보존 기록의 인증된 snapshot을 확인하지 못해 계속하기를 사용할 수 없습니다."
        )
      )
      : ""
  );
  elements.conversationContext.dataset.mode = archive ? "archive" : "active";
  elements.timelineKicker.textContent = archive
    ? session ? "IMMUTABLE SNAPSHOT + LIVE TAIL" : "READ-ONLY ARCHIVE"
    : conversation?.continuation
      ? "CONTINUED SESSION + LIVE SIGNAL"
      : "ACTIVE SESSION + LIVE SIGNAL";
  elements.timelineTitle.textContent = archive
    ? session
      ? `${selectedSessionLabel} · ${sessionId(session) || "id 미기록"}`
      : "세션을 선택하세요"
    : conversation ? `대화 · seed ${conversation.seed}` : "현재 대화";
  elements.archiveBreadcrumbLabel.textContent = session
    ? `${runId(run) || "run id 미기록"} / ${sessionId(session) || "session id 미기록"}`
    : "선택한 보존 세션";
  elements.timelineSubtitle.textContent = archive
    ? run
      ? `run ${runId(run) || "id 미기록"} · immutable snapshot과 이후 live tail을 분리해 표시`
      : "왼쪽에서 보존된 실행과 세션을 선택하세요."
    : "Target 확정 응답과 Observer 실시간 신호를 하나의 시간선에 표시합니다.";
  elements.timelineCompleteness.hidden = !archive || !run;
  elements.timelineCompleteness.textContent = completeness.label;
  elements.timelineCompleteness.dataset.state = completeness.state;
  elements.timelineCompleteness.title = completeness.detail;
  elements.timelineIdentity.textContent = `${
    archive ? "당시" : "현재"
  } 모델·프레임워크 · ${summary.text}`;
  elements.timelineIdentity.title = summary.title;
  elements.timelineIdentity.dataset.state = identity.state;
  elements.conversationProfile.textContent = profile.state === "ready"
    ? profile.label
    : "프로필 미기록";
  elements.conversationProfile.dataset.state = profile.state;
  elements.conversationProfile.title = profile.state === "ready"
    ? "Target manifest의 context · attention · support profile"
    : "Target manifest에 실행 프로필 정보가 없습니다.";
  elements.conversationEnvironmentDetail.disabled = !manifest;
  elements.timelineNotice.textContent = archive
    ? session
      ? continuationBoundaryReason || projection.capability.reason || (
        `${completeness.detail} snapshot은 읽기 전용이며 live tail은 별도 경계 뒤에 표시합니다.`
      )
      : "실행과 세션을 선택하면 당시 메시지와 도구 단계를 재구성합니다."
    : continuationAction.reason
      || projection.capability.reason
      || state.continuationPrefix.error
      || (!conversation
        ? "새 대화를 시작하면 격리된 Target 세션이 만들어집니다."
        : "")
      || (state.continuationPrefix.loading
        ? "이전 보존 대화를 읽기 전용 prefix로 불러오고 있습니다."
        : "메시지와 실행 신호는 정확한 scope와 공개 상관관계로만 합쳐집니다.");
  elements.timelineNotice.dataset.priority = (
    continuationBoundaryReason
    || projection.capability.reason
    || state.continuationPrefix.error
  ) ? "important" : "routine";
  const liveHistory = liveStoreTruncationView(state.live);
  elements.liveHistoryNote.hidden = liveHistory.hidden;
  elements.liveHistoryNote.textContent = liveHistory.label;
  elements.continueConversation.hidden = (
    (!archive || !session)
    && !continuationRecovery.retry
  );
  elements.continueConversation.disabled = continuationRecovery.retry
    ? (
      state.continuing
      || modelTransitionBusy()
      || !state.modelControl.targetAvailable
    )
    : (
      !projection.capability.canContinue
      || state.continuing
      || continuationPending.blocked
      || snapshotUnavailable
      || (archive && observation.continuationBlocked)
    );
  elements.continueConversation.textContent = state.continuing
    ? "새 대화 준비 중…"
    : continuationRecovery.retry
      ? "같은 요청으로 다시 확인"
      : "이 기록에서 계속";
  if (continuationAction.pending) {
    elements.continueStatus.textContent = continuationAction.reason;
  }
  elements.liveStatus.hidden = archive && !session;
  elements.archiveFooter.hidden = !archive || !session;
  elements.composer.hidden = archive;
  const pagination = archiveEventPaginationView({
    archiveMode: archive,
    hasSession: Boolean(session),
    nextCursor: state.archive.nextEventCursor,
    recordCount: state.archive.records.length,
    capped: state.archive.capped,
    loading: state.archive.eventsLoading,
  });
  elements.archiveWindowNote.textContent = pagination.note;
  elements.loadMoreEvents.hidden = pagination.hidden;
  elements.loadMoreEvents.disabled = pagination.disabled;
  elements.loadMoreEvents.textContent = pagination.label;

  if (archive) {
    elements.conversationTitle.textContent = session
      ? `${selectedSessionLabel} · ${sessionId(session) || "id 미기록"}`
      : "보존 기록";
    elements.conversationState.textContent = "읽기 전용";
    elements.conversationState.dataset.state = "ready";
    return;
  }
  elements.conversationTitle.textContent = conversation
    ? `대화 · seed ${conversation.seed}`
    : "새 대화를 시작하세요";
  const displayState = modelTransitionBusy()
    ? "running"
    : state.sending || state.continuing
      ? "running"
      : (conversation?.status || "idle");
  const labels = {
    failed: "확인 필요",
    idle: conversation ? "준비" : "대기",
    running: modelTransitionBusy() ? "모델 전환 중" : "실행 중",
    unavailable: "사용 불가",
  };
  elements.conversationState.textContent = labels[displayState] || displayState;
  elements.conversationState.dataset.state = displayState;
}

function renderConversationEmptyState(projection) {
  const view = conversationEmptyStateView({
    mode: state.mode,
    capabilityState: projection.capability.state,
    hasConversation: Boolean(state.conversation),
    hasRun: Boolean(state.archive.selectedRun),
    hasSession: Boolean(state.archive.selectedSession),
    loading: state.archive.eventsLoading,
    itemCount: projection.items.length,
  });
  const copy = {
    "active-start": {
      kicker: "NO ACTIVE SESSION",
      title: "격리된 새 세션에서 시작합니다",
      description: "새 대화는 별도의 Target session으로 생성되며 실행 출처와 시각이 함께 기록됩니다.",
    },
    "active-ready": {
      kicker: "SESSION READY",
      title: "첫 메시지를 보내세요",
      description: "이 세션의 확정 응답과 실시간 실행 신호가 같은 시간선에 표시됩니다.",
    },
    "archive-select-run": {
      kicker: "PERSISTED ARCHIVE",
      title: "실행 기록을 선택하세요",
      description: "보존된 원본을 수정하지 않고 실행과 세션을 단계적으로 탐색합니다.",
    },
    "archive-select-session": {
      kicker: "SELECT A SESSION",
      title: "세션을 선택하세요",
      description: "선택한 실행에 속한 각 세션은 서로 분리된 읽기 전용 기록입니다.",
    },
    "archive-loading": {
      kicker: "LOADING SNAPSHOT",
      title: "보존 기록을 불러오고 있습니다",
      description: "인증된 snapshot과 이벤트 경계를 확인하는 동안 원본은 변경되지 않습니다.",
    },
    "archive-empty": {
      kicker: "EMPTY SNAPSHOT",
      title: "표시할 대화 기록이 없습니다",
      description: "선택한 세션에 보존된 메시지나 도구 단계가 아직 없습니다.",
    },
    "invalid-scope": {
      kicker: "INVALID SCOPE",
      title: "대화 범위를 확인할 수 없습니다",
      description: "선택한 실행과 세션 식별자가 올바르지 않아 기록을 표시하지 않습니다.",
    },
  }[view.kind];
  elements.emptyState.hidden = !view.visible;
  elements.emptyState.dataset.kind = view.kind;
  elements.emptyState.dataset.readOnly = String(view.readOnly);
  elements.emptyNewConversation.hidden = view.action !== "new-conversation";
  if (!copy) return;
  elements.emptyFields.kicker.textContent = copy.kicker;
  elements.emptyFields.title.textContent = copy.title;
  elements.emptyFields.description.textContent = copy.description;
}

function syncConversationViewport(projection, { restoreModeViewport = false } = {}) {
  if (!conversationViewportIsVisible()) return;
  const nearBottom = restoreModeViewport
    ? state.conversationViewport.followLatest
    : isNearConversationBottom();
  const anchor = restoreModeViewport
    ? state.conversationResizeAnchor || { key: null, offset: 0 }
    : nearBottom
      ? { key: null, offset: 0 }
      : captureConversationAnchor(elements.conversationScroll, elements.messageList)
        || { key: null, offset: 0 };
  reconcileConversationRows(projection);
  state.conversationViewport = nextConversationViewport(state.conversationViewport, {
    scopeKey: projection.scopeKey,
    itemKeys: projection.itemKeys,
    itemRevisions: projection.itemRevisions,
    nearBottom,
    anchorKey: anchor.key,
    anchorOffset: anchor.offset,
  });
  if (state.conversationViewport.scrollAction === "latest") {
    elements.conversationScroll.scrollTop = elements.conversationScroll.scrollHeight;
  } else if (
    state.conversationViewport.scrollAction === "anchor"
    && state.conversationViewport.anchorKey
  ) {
    restoreConversationAnchor(elements.conversationScroll, state.conversationRows, {
      key: state.conversationViewport.anchorKey,
      offset: state.conversationViewport.anchorOffset,
    });
  }
  rememberConversationResizeAnchor();
  renderConversationLatest();
}

function renderConversation({ restoreModeViewport = false } = {}) {
  const projection = currentTimelineProjection();
  renderTimelineContext(projection);
  renderConversationEmptyState(projection);
  elements.retryRow.hidden = state.retry === null || state.mode === "archive";
  if (state.retry) elements.retryMessage.textContent = state.retry.message;
  syncConversationViewport(projection, { restoreModeViewport });
  announceConversationState(projection);

  const ready = projection.capability.canSend && conversationCanSend();
  elements.messageInput.disabled = !ready;
  elements.sendMessage.disabled = !ready || !elements.messageInput.value.trim();
  elements.newConversation.disabled = (
    conversationIsRunning()
    || state.continuing
    || currentContinuationPending().pending
    || modelTransitionBusy()
    || !state.modelControl.targetAvailable
  );
  elements.emptyNewConversation.disabled = elements.newConversation.disabled;
  renderContextUsage();
  updateComposerHint();
}

// A streaming turn can emit thousands of deltas. Collapse keyed row updates to
// one animation frame while preserving every producer record in the reducer.
function scheduleLiveRender() {
  if (state.liveRenderFrame !== null) return;
  const authEpochCurrent = captureAuthEpoch();
  const frame = window.requestAnimationFrame(() => {
    if (state.liveRenderFrame !== frame) return;
    state.liveRenderFrame = null;
    if (!authEpochCurrent()) return;
    renderConversation();
  });
  state.liveRenderFrame = frame;
}

function cancelLiveRender() {
  if (state.liveRenderFrame === null) return;
  window.cancelAnimationFrame(state.liveRenderFrame);
  state.liveRenderFrame = null;
}

function resetLiveRecords() {
  cancelLiveRender();
  state.live = createLiveStore();
}

function scrollConversation() {
  const authEpochCurrent = captureAuthEpoch();
  state.conversationViewport = {
    ...state.conversationViewport,
    followLatest: true,
    unseenCount: 0,
    unseenKeys: [],
  };
  window.requestAnimationFrame(() => {
    if (!authEpochCurrent()) return;
    elements.conversationScroll.scrollTop = elements.conversationScroll.scrollHeight;
    state.conversationResizeAnchor = null;
    renderConversationLatest();
  });
}

function stopStream() {
  eventSourceOwner.stop();
}

function startStream() {
  stopStream();
  state.observation = createObservationState();
  resetLiveRecords();
  renderConversation();
  const authEpochCurrent = captureAuthEpoch();
  const conversation = state.conversation;
  if (!conversation) {
    setLiveConnection("idle", "대기");
    return;
  }
  if (conversation.live_available === false || state.capabilities?.live?.configured === false) {
    setLiveConnection("unavailable", "관측 미설정");
    return;
  }

  const source = eventSourceOwner.replace(
    `/v1/conversations/${encodeURIComponent(conversation.id)}/stream`,
    { withCredentials: true },
  );
  setLiveConnection("idle", "연결 중");
  source.addEventListener("open", () => {
    if (!authEpochCurrent() || !eventSourceOwner.isCurrent(source)) return;
    setLiveConnection("syncing", "기록 동기화 중");
  });
  source.addEventListener("live-caught-up", (event) => {
    if (!authEpochCurrent() || !eventSourceOwner.isCurrent(source)) return;
    try {
      const status = JSON.parse(event.data);
      if (
        status.state !== "live"
        || !Number.isSafeInteger(status.cursor)
        || status.cursor < 0
      ) throw new TypeError("invalid live freshness state");
      setLiveConnection("live", status.label || "연결됨");
    } catch {
      setLiveConnection("failed", "동기화 신호 오류");
    }
  });
  source.addEventListener("telemetry", (event) => {
    if (!authEpochCurrent() || !eventSourceOwner.isCurrent(source)) return;
    try {
      const record = JSON.parse(event.data);
      if (appendLiveRecord(state.live, record)) scheduleLiveRender();
      if (state.sending) setLiveStatus("running", "실행 중");
    } catch {
      setLiveConnection("failed", "이벤트 오류");
    }
  });
  source.addEventListener("live-status", (event) => {
    if (!authEpochCurrent() || !eventSourceOwner.isCurrent(source)) return;
    try {
      const status = JSON.parse(event.data);
      setLiveConnection(status.state || "unavailable", status.label || "관측 중단");
    } catch {
      setLiveConnection("unavailable", "관측 중단");
    }
    eventSourceOwner.release(source);
  });
  source.addEventListener("error", () => {
    if (!authEpochCurrent() || !eventSourceOwner.isCurrent(source)) return;
    setLiveConnection("unavailable", "재연결 중");
    probeAuthentication();
  });
}

function setObservationPresentation() {
  const view = observationView(
    state.observation,
    state.archive.continuationEligibility,
    state.archive.snapshotCursor,
  );
  const connectionState = {
    connecting: "idle",
    syncing: "syncing",
    live: "live",
    unavailable: "unavailable",
  }[state.observation.connection] || "idle";
  const connectionLabel = {
    connecting: "연결 중",
    syncing: "기록 동기화 중",
  }[state.observation.connection];
  setLiveConnection(connectionState, connectionLabel || view.label);
}

function observationSelectionIsCurrent({
  epoch,
  selectionEpoch,
  runId: expectedRunId,
  sessionId: expectedSessionId,
  terminalCursor,
}) {
  return (
    epoch === state.archive.epoch
    && selectionEpoch === state.observationSelectionEpoch
    && selectionEpoch === state.observation.selectionEpoch
    && state.mode === "archive"
    && runId(state.archive.selectedRun) === expectedRunId
    && sessionId(state.archive.selectedSession) === expectedSessionId
    && state.observation.scope?.runId === expectedRunId
    && state.observation.scope?.sessionId === expectedSessionId
    && (
      terminalCursor === undefined
      || terminalCursor === state.observation.terminalCursor
    )
  );
}

async function refreshObservationSnapshot(selection) {
  if (!observationSelectionIsCurrent(selection)) return;
  const loaded = await loadEvents({
    append: false,
    epoch: selection.epoch,
    selectionEpoch: selection.selectionEpoch,
    terminalCursor: selection.terminalCursor,
  });
  if (!observationSelectionIsCurrent(selection)) return;
  state.observation = observationTransition(state.observation, {
    type: "snapshot-refreshed",
    selectionEpoch: selection.selectionEpoch,
    terminalCursor: selection.terminalCursor,
    snapshotCursor: state.archive.snapshotCursor,
    eligibility: loaded === true && state.archive.snapshotState === "ready"
      ? state.archive.continuationEligibility
      : emptyContinuationEligibility(),
  });
  setObservationPresentation();
  renderConversation();
}

function startObservationStream() {
  stopStream();
  resetLiveRecords();
  const selectedRunId = runId(state.archive.selectedRun);
  const selectedSessionId = sessionId(state.archive.selectedSession);
  state.observationSelectionEpoch += 1;
  const selectionEpoch = state.observationSelectionEpoch;
  state.observation = observationTransition(createObservationState(), {
    type: "select",
    runId: selectedRunId,
    sessionId: selectedSessionId,
    cursor: state.archive.snapshotCursor,
    selectionEpoch,
  });
  state.observation = observationTransition(state.observation, {
    type: "bootstrap-snapshot",
    selectionEpoch,
    snapshotCursor: state.archive.snapshotCursor,
    eligibility: state.archive.continuationEligibility,
  });
  if (state.observation.scope === null) {
    setObservationPresentation();
    return;
  }

  const selection = {
    epoch: state.archive.epoch,
    selectionEpoch,
    runId: selectedRunId,
    sessionId: selectedSessionId,
  };
  const authEpochCurrent = captureAuthEpoch();
  const source = eventSourceOwner.replace(
    queryPath("/v1/observations/stream", {
      run_id: selectedRunId,
      session_id: selectedSessionId,
      after: state.archive.snapshotCursor,
    }),
    { withCredentials: true },
  );
  setObservationPresentation();

  source.addEventListener("open", () => {
    if (
      !authEpochCurrent()
      || !eventSourceOwner.isCurrent(source)
      || !observationSelectionIsCurrent(selection)
    ) return;
    state.observation = observationTransition(state.observation, {
      type: "opened",
      selectionEpoch,
    });
    setObservationPresentation();
  });
  source.addEventListener("live-caught-up", (event) => {
    if (
      !authEpochCurrent()
      || !eventSourceOwner.isCurrent(source)
      || !observationSelectionIsCurrent(selection)
    ) return;
    try {
      const status = JSON.parse(event.data);
      if (
        status.state !== "live"
        || !Number.isSafeInteger(status.cursor)
        || status.cursor < state.observation.cursor
      ) throw new TypeError("invalid observation freshness state");
      state.observation = observationTransition(state.observation, {
        type: "caught-up",
        cursor: status.cursor,
        selectionEpoch,
      });
      setObservationPresentation();
    } catch {
      state.observation = observationTransition(state.observation, {
        type: "stream-unavailable",
        selectionEpoch,
      });
      eventSourceOwner.release(source);
      setObservationPresentation();
    }
  });
  source.addEventListener("telemetry", (event) => {
    if (!authEpochCurrent()) return;
    try {
      const record = JSON.parse(event.data);
      const prior = state.observation;
      const telemetry = observationStreamTelemetryTransition(prior, record, {
        source,
        currentSource: eventSourceOwner.current(),
        selectionEpoch,
      });
      if (!telemetry.current) return;
      const next = telemetry.state;
      state.observation = next;
      if (next.connection === "unavailable") {
        eventSourceOwner.release(source);
        setObservationPresentation();
        return;
      }
      if (!telemetry.append) return;
      if (appendLiveRecord(state.live, record)) scheduleLiveRender();
      setObservationPresentation();
      if (
        next.finality !== "sealing"
        || next.terminalCursor === prior.terminalCursor
      ) return;
      void refreshObservationSnapshot({
        ...selection,
        terminalCursor: next.terminalCursor,
      });
    } catch {
      state.observation = observationTransition(state.observation, {
        type: "stream-unavailable",
        selectionEpoch,
      });
      eventSourceOwner.release(source);
      setObservationPresentation();
    }
  });
  source.addEventListener("live-status", () => {
    if (!authEpochCurrent() || !eventSourceOwner.isCurrent(source)) return;
    state.observation = observationTransition(state.observation, {
      type: "stream-unavailable",
      selectionEpoch,
    });
    eventSourceOwner.release(source);
    setObservationPresentation();
  });
  source.addEventListener("error", () => {
    if (!authEpochCurrent() || !eventSourceOwner.isCurrent(source)) return;
    state.observation = observationTransition(state.observation, {
      type: "stream-unavailable",
      selectionEpoch,
    });
    setObservationPresentation();
    probeAuthentication();
  });
}

function syncModeStream(archive) {
  state.archive.eventsLoading = false;
  state.archive.eventsLoadToken = null;
  if (archive) {
    stopStream();
    resetLiveRecords();
    state.observation = createObservationState();
    if (state.archive.selectedSession === null) {
      setLiveConnection("idle", "대기");
    } else if (state.archive.snapshotState === "ready") {
      startObservationStream();
    } else {
      void loadSelectedSessionObservation({ epoch: state.archive.epoch });
    }
    return;
  }
  startStream();
}

function recoverCurrentModeStream({ restart = false } = {}) {
  const route = streamRecoveryRoute(state.mode, { restart });
  if (route === "active") {
    startStream();
  } else if (route === "archive") {
    syncModeStream(true);
  } else {
    renderConversation();
  }
}

function selectedValue(value, ...keys) {
  return keys.map((key) => value?.[key]).find(
    (candidate) => typeof candidate === "string" && candidate,
  ) || "";
}

function runId(run) {
  return selectedValue(run, "run_id", "id");
}

function sessionId(session) {
  return selectedValue(session, "session_id", "id");
}

function cursorValue(response) {
  const value = response?.next_cursor;
  return typeof value === "string" || Number.isSafeInteger(value) ? value : null;
}

function arrayValue(response, ...keys) {
  for (const key of keys) {
    if (Array.isArray(response?.[key])) return response[key];
  }
  return [];
}

function queryPath(path, values) {
  const parameters = new URLSearchParams();
  for (const [key, value] of Object.entries(values)) {
    if (value !== null && value !== undefined && value !== "") {
      parameters.set(key, String(value));
    }
  }
  return `${path}?${parameters}`;
}

function runManifest(run) {
  return run?.target_manifest || run?.manifest || null;
}

function runTime(run) {
  return run?.last_occurred_at || run?.last_at || run?.created_at || run?.first_occurred_at;
}

function sessionTime(session) {
  return (
    session?.last_occurred_at
    || session?.last_at
    || session?.created_at
    || session?.first_occurred_at
  );
}

function catalogButton(
  primary,
  secondary,
  selected,
  onClick,
  sessionIdentity = null,
  badge = "",
) {
  const item = createElement("li", "catalog-item");
  const button = createElement("button");
  button.type = "button";
  button.setAttribute("aria-current", String(selected));
  if (sessionIdentity !== null) button.dataset.sessionId = sessionIdentity;
  const primaryLabel = createElement("strong", "", primary);
  if (badge) primaryLabel.append(createElement("span", "catalog-badge", badge));
  button.append(primaryLabel, createElement("span", "", secondary));
  button.addEventListener("click", onClick);
  item.append(button);
  return item;
}

function renderRunCatalog() {
  elements.runList.replaceChildren();
  for (const run of state.archive.runs) {
    const id = runId(run);
    const identity = formatTargetSummary(normalizeTargetManifest(runManifest(run)));
    const timestamp = formatTimestamp(runTime(run));
    elements.runList.append(catalogButton(
      id || "run id 미기록",
      `${timestamp.text} · ${identity.text}`,
      Boolean(id) && id === runId(state.archive.selectedRun),
      () => selectRun(run),
    ));
  }
  elements.loadMoreRuns.hidden = state.archive.nextRunCursor === null;
  elements.archiveStatus.textContent = state.archive.runs.length === 0
    ? "저장된 실행이 없거나 Observer archive가 아직 연결되지 않았습니다."
    : `실행 ${state.archive.runs.length.toLocaleString("ko-KR")}개 · 읽기 전용`;
}

function renderSessionCatalog() {
  elements.sessionList.replaceChildren();
  elements.sessionPlaceholder.hidden = state.archive.selectedRun !== null;
  const currentScope = telemetryScopeReference(state.conversation);
  const selectedRunId = runId(state.archive.selectedRun);
  const unseenSessionIds = new Set(
    state.archive.sessionDiscovery.runId === selectedRunId
      ? state.archive.sessionDiscovery.unseenIds
      : [],
  );
  for (const session of state.archive.sessions) {
    const id = sessionId(session);
    const unseen = unseenSessionIds.has(id);
    const count = (
      session.interaction_count
      ?? session.message_count
      ?? session.event_count
      ?? "?"
    );
    const timestamp = formatTimestamp(sessionTime(session));
    const label = observationSessionLabel({
      runId: selectedRunId,
      sessionId: id,
    }, currentScope);
    elements.sessionList.append(catalogButton(
      id || "session id 미기록",
      `${label} · ${timestamp.text} · 기록 ${count}`,
      Boolean(id) && id === sessionId(state.archive.selectedSession),
      () => selectSession(session),
      id,
      unseen ? "새 관측" : "",
    ));
  }
  elements.loadMoreSessions.hidden = state.archive.nextSessionCursor === null;
}

function selectedSessionButton() {
  return [...elements.sessionList.querySelectorAll("button")].find(
    (button) => (
      button.dataset.sessionId === sessionId(state.archive.selectedSession)
    ),
  ) || null;
}

function normalizeArchiveRecord(value) {
  if (value?.event?.kind) return value;
  if (value?.record?.event?.kind) return value.record;
  if (value?.kind) return { id: value.id, event: value };
  return value;
}

async function loadRuns({ append = false, refresh = false } = {}) {
  const authEpochCurrent = captureAuthEpoch();
  const epoch = state.archive.epoch;
  const authority = append
    ? state.archive.runCatalogAuthority
    : state.archive.runCatalogAuthority + 1;
  if (!append) state.archive.runCatalogAuthority = authority;
  const stillCurrent = () => (
    authEpochCurrent()
    && epoch === state.archive.epoch
    && authority === state.archive.runCatalogAuthority
  );
  elements.refreshArchive.disabled = true;
  try {
    const response = await request(queryPath("/v1/archive/runs", {
      cursor: append ? state.archive.nextRunCursor : null,
      limit: RUN_PAGE_LIMIT,
    }));
    if (!stillCurrent()) return;
    const incoming = arrayValue(response, "runs", "items");
    const replaceCursor = !refresh || state.archive.runs.length === 0;
    state.archive.runs = refresh
      ? mergeCatalogRefresh(incoming, state.archive.runs, runId, MAX_CATALOG_ITEMS)
      : mergeCatalogRefresh(
          append ? state.archive.runs : incoming,
          append ? incoming : [],
          runId,
          MAX_CATALOG_ITEMS,
        );
    if (replaceCursor) state.archive.nextRunCursor = cursorValue(response);
    const selectedRunId = runId(state.archive.selectedRun);
    if (selectedRunId) {
      state.archive.selectedRun = state.archive.runs.find(
        (candidate) => runId(candidate) === selectedRunId,
      ) || state.archive.selectedRun;
    }
    renderRunCatalog();
  } catch (error) {
    if (!stillCurrent()) return;
    if (error instanceof RequestError && error.status === 401) {
      showLogin("Operator 세션이 만료되었습니다. 다시 로그인하세요.");
      return;
    }
    elements.archiveStatus.textContent = error.status === 404
      ? "Observer archive가 이 Operator에 구성되지 않았습니다."
      : (error.message || "보존 실행을 불러오지 못했습니다.");
  } finally {
    if (stillCurrent()) elements.refreshArchive.disabled = false;
  }
}

function selectRun(run) {
  stopStream();
  resetLiveRecords();
  state.observation = createObservationState();
  state.archive.epoch += 1;
  const epoch = state.archive.epoch;
  state.archive.sessionDiscovery = sessionDiscoveryTransition(
    state.archive.sessionDiscovery,
    { type: "select-run", runId: runId(run) },
  );
  state.archive.selectedRun = run;
  state.archive.selectedSession = null;
  state.archive.sessions = [];
  state.archive.records = [];
  state.archive.nextSessionCursor = null;
  state.archive.nextEventCursor = null;
  state.archive.capped = false;
  state.archive.eventsLoading = false;
  state.archive.eventsLoadToken = null;
  state.archive.snapshot = "";
  state.archive.snapshotCursor = 0;
  state.archive.snapshotState = "none";
  state.archive.snapshotError = "";
  state.archive.continuationEligibility = emptyContinuationEligibility();
  setMode("archive");
  applyArchiveSurface({ type: "select-run" });
  renderRunCatalog();
  renderSessionCatalog();
  renderConversation();
  return loadSessions({ epoch });
}

async function loadSessions({
  append = false,
  refresh = false,
  polling = false,
  epoch = state.archive.epoch,
} = {}) {
  const authEpochCurrent = captureAuthEpoch();
  const id = runId(state.archive.selectedRun);
  if (!id) return;
  const authority = append
    ? state.archive.sessionCatalogAuthority
    : state.archive.sessionCatalogAuthority + 1;
  if (!append) state.archive.sessionCatalogAuthority = authority;
  const stillCurrent = () => (
    authEpochCurrent()
    && epoch === state.archive.epoch
    && runId(state.archive.selectedRun) === id
    && authority === state.archive.sessionCatalogAuthority
  );
  elements.loadMoreSessions.disabled = true;
  try {
    const response = await request(queryPath("/v1/archive/sessions", {
      run_id: id,
      cursor: append ? state.archive.nextSessionCursor : null,
      limit: SESSION_PAGE_LIMIT,
    }));
    if (!stillCurrent()) return;
    const incoming = arrayValue(response, "sessions", "items");
    const replaceCursor = !refresh || state.archive.sessions.length === 0;
    state.archive.sessions = refresh
      ? mergeCatalogRefresh(incoming, state.archive.sessions, sessionId, MAX_CATALOG_ITEMS)
      : mergeCatalogRefresh(
          append ? state.archive.sessions : incoming,
          append ? incoming : [],
          sessionId,
          MAX_CATALOG_ITEMS,
        );
    if (replaceCursor) state.archive.nextSessionCursor = cursorValue(response);
    state.archive.selectedSession = refreshCatalogSelection(
      state.archive.selectedSession,
      state.archive.sessions,
      sessionId,
    );
    state.archive.sessionDiscovery = sessionDiscoveryTransition(
      state.archive.sessionDiscovery,
      {
        type: "sessions-loaded",
        runId: id,
        sessionIds: state.archive.sessions.map(sessionId),
        polling,
      },
    );
    renderSessionCatalog();
  } catch (error) {
    if (!stillCurrent()) return;
    handleError(error, "세션 목록을 불러오지 못했습니다.");
  } finally {
    if (stillCurrent()) elements.loadMoreSessions.disabled = false;
  }
}

async function selectSession(session) {
  state.archiveCatalogScrollTop = elements.archivePanel.scrollTop;
  state.archive.sessionDiscovery = sessionDiscoveryTransition(
    state.archive.sessionDiscovery,
    {
      type: "acknowledge",
      runId: runId(state.archive.selectedRun),
      sessionId: sessionId(session),
      direct: true,
    },
  );
  const selectedSessionUnchanged = (
    Boolean(sessionId(session))
    && sessionId(session) === sessionId(state.archive.selectedSession)
  );
  if (selectedSessionUnchanged) {
    renderSessionCatalog();
    applyArchiveSurface({ type: "select-session" });
    renderConversation({ restoreModeViewport: true });
    if (
      state.archive.snapshotState !== "ready"
      && !state.archive.eventsLoading
    ) {
      return loadSelectedSessionObservation({ epoch: state.archive.epoch });
    }
    return;
  }
  stopStream();
  resetLiveRecords();
  state.observation = createObservationState();
  state.archive.epoch += 1;
  const epoch = state.archive.epoch;
  state.archive.selectedSession = session;
  state.archive.records = [];
  state.archive.nextEventCursor = null;
  state.archive.capped = false;
  state.archive.eventsLoading = false;
  state.archive.eventsLoadToken = null;
  state.archive.snapshot = "";
  state.archive.snapshotCursor = 0;
  state.archive.snapshotState = "none";
  state.archive.snapshotError = "";
  state.archive.continuationEligibility = emptyContinuationEligibility();
  renderSessionCatalog();
  applyArchiveSurface({ type: "select-session" });
  elements.continueStatus.textContent = "";
  renderConversation();
  return loadSelectedSessionObservation({ epoch });
}

async function loadSelectedSessionObservation({ epoch = state.archive.epoch } = {}) {
  const authEpochCurrent = captureAuthEpoch();
  const selectedRunId = runId(state.archive.selectedRun);
  const selectedSessionId = sessionId(state.archive.selectedSession);
  if (!selectedRunId || !selectedSessionId) return false;
  const loaded = await loadEvents({ epoch });
  if (
    loaded === true
    && authEpochCurrent()
    && epoch === state.archive.epoch
    && state.mode === "archive"
    && runId(state.archive.selectedRun) === selectedRunId
    && sessionId(state.archive.selectedSession) === selectedSessionId
  ) {
    startObservationStream();
    return true;
  }
  return false;
}

async function loadContinuationEligibility({
  epoch,
  selectedRunId,
  selectedSessionId,
  snapshot,
  snapshotCursor,
  selectionEpoch = null,
  terminalCursor = null,
  loadToken,
}) {
  const authEpochCurrent = captureAuthEpoch();
  const stillCurrent = () => (
    authEpochCurrent()
    && epoch === state.archive.epoch
    && runId(state.archive.selectedRun) === selectedRunId
    && sessionId(state.archive.selectedSession) === selectedSessionId
    && state.archive.eventsLoadToken === loadToken
    && (
      selectionEpoch === null
      || (
        state.mode === "archive"
        && selectionEpoch === state.observationSelectionEpoch
        && selectionEpoch === state.observation.selectionEpoch
        && state.observation.scope?.runId === selectedRunId
        && state.observation.scope?.sessionId === selectedSessionId
        && state.observation.finality === "sealing"
        && terminalCursor === state.observation.terminalCursor
      )
    )
  );
  try {
    const response = await request("/v1/archive/continuation-eligibility", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        source: {
          run_id: selectedRunId,
          session_id: selectedSessionId,
          snapshot,
        },
      }),
    });
    if (!stillCurrent()) return null;
    return continuationEligibilityAfterResponse(response, {
      runId: selectedRunId,
      sessionId: selectedSessionId,
      snapshotCursor,
    });
  } catch (error) {
    if (!stillCurrent()) return null;
    if (error instanceof RequestError && error.status === 401) {
      handleError(error, "보존 기록의 재개 가능성을 확인하지 못했습니다.");
      return null;
    }
    return continuationEligibilityAfterTransport(error);
  }
}

async function loadEvents({
  append = false,
  epoch = state.archive.epoch,
  selectionEpoch = null,
  terminalCursor = null,
} = {}) {
  const authEpochCurrent = captureAuthEpoch();
  const id = runId(state.archive.selectedRun);
  const selectedSessionId = sessionId(state.archive.selectedSession);
  if (!id || !selectedSessionId) return false;
  const loadToken = {};
  const stillCurrent = () => (
    authEpochCurrent()
    && epoch === state.archive.epoch
    && runId(state.archive.selectedRun) === id
    && sessionId(state.archive.selectedSession) === selectedSessionId
    && state.archive.eventsLoadToken === loadToken
    && (
      selectionEpoch === null
      || (
        state.mode === "archive"
        && selectionEpoch === state.observationSelectionEpoch
        && selectionEpoch === state.observation.selectionEpoch
        && state.observation.scope?.runId === id
        && state.observation.scope?.sessionId === selectedSessionId
        && state.observation.finality === "sealing"
        && terminalCursor === state.observation.terminalCursor
      )
    )
  );
  state.archive.eventsLoadToken = loadToken;
  state.archive.eventsLoading = true;
  renderConversation();
  let loaded = false;
  try {
    const response = await request(queryPath("/v1/archive/events", {
      run_id: id,
      session_id: selectedSessionId,
      snapshot: append ? state.archive.snapshot : null,
      after: append ? state.archive.nextEventCursor : null,
      limit: EVENT_PAGE_LIMIT,
    }));
    if (!stillCurrent()) return;
    const snapshot = archiveContinuationSnapshotAfter(
      append ? state.archive.snapshot : "",
      response.snapshot,
      { append },
    );
    const snapshotCursor = response.snapshot_cursor;
    if (
      !Number.isSafeInteger(snapshotCursor)
      || snapshotCursor < 0
      || (append && snapshotCursor !== state.archive.snapshotCursor)
    ) throw new TypeError("invalid archive snapshot cursor");
    const incoming = arrayValue(response, "events", "records", "items")
      .map(normalizeArchiveRecord);
    const existing = append ? state.archive.records : [];
    const capped = (
      state.archive.capped
      || existing.length + incoming.length > MAX_ARCHIVE_RECORDS
      || response.truncated === true
    );
    const records = mergeArchiveRecords(existing, incoming, MAX_ARCHIVE_RECORDS);
    const nextEventCursor = cursorValue(response);
    let continuationEligibility = append
      ? state.archive.continuationEligibility
      : emptyContinuationEligibility();
    if (!append) {
      if (
        snapshot.state === "ready"
        && state.capabilities?.archive?.continuation === true
      ) {
        continuationEligibility = await loadContinuationEligibility({
          epoch,
          selectedRunId: id,
          selectedSessionId,
          snapshot: snapshot.snapshot,
          snapshotCursor,
          selectionEpoch,
          terminalCursor,
          loadToken,
        });
        if (continuationEligibility === null || !stillCurrent()) return false;
      }
    }
    if (!stillCurrent()) return false;
    state.archive.snapshot = snapshot.snapshot;
    state.archive.snapshotCursor = snapshotCursor;
    state.archive.snapshotState = snapshot.state;
    state.archive.snapshotError = snapshot.error;
    state.archive.continuationEligibility = continuationEligibility;
    state.archive.capped = capped;
    state.archive.records = records;
    state.archive.nextEventCursor = nextEventCursor;
    loaded = true;
    renderConversation();
  } catch (error) {
    if (!stillCurrent()) return;
    handleError(error, "보존 이벤트를 불러오지 못했습니다.");
  } finally {
    if (state.archive.eventsLoadToken === loadToken) {
      state.archive.eventsLoadToken = null;
      state.archive.eventsLoading = false;
      renderConversation();
    }
  }
  return loaded;
}

async function hydrateContinuationPrefix() {
  const identity = state.continuationPrefix.identity;
  const scope = state.continuationPrefix.scope;
  if (
    !identity
    || !scope
    || state.continuationPrefix.loading
    || ["complete", "partial"].includes(state.continuationPrefix.windowState)
    || state.capabilities?.archive?.configured !== true
  ) return;
  const authEpochCurrent = captureAuthEpoch();
  const prefixStillCurrent = () => (
    authEpochCurrent()
    && state.continuationPrefix.identity?.key === identity.key
    && continuationPrefixIdentityMatches(identity, state.conversation)
  );
  state.continuationPrefix.loading = true;
  state.continuationPrefix.windowState = "scanning";
  state.continuationPrefix.records = [];
  state.continuationPrefix.error = "";
  let scan = startContinuationPrefixScan(identity, {
    maxRecords: MAX_ARCHIVE_RECORDS,
  });
  let prefixSnapshot = "";
  renderConversation();
  try {
    while (scan.status === "scanning") {
      const limit = continuationPrefixScanRequestLimit(scan, EVENT_PAGE_LIMIT);
      const response = await request(queryPath("/v1/archive/events", {
        run_id: scope.runId,
        session_id: scope.sessionId,
        snapshot: prefixSnapshot || null,
        after: scan.nextCursor,
        limit,
      }));
      if (!prefixStillCurrent()) return;
      const snapshot = archiveContinuationSnapshotAfter(
        prefixSnapshot,
        response.snapshot,
        { append: Boolean(prefixSnapshot) },
      );
      if (snapshot.state !== "ready") throw new TypeError(snapshot.error);
      prefixSnapshot = snapshot.snapshot;
      const incoming = arrayValue(response, "events", "records", "items")
        .map(normalizeArchiveRecord);
      scan = advanceContinuationPrefixScan(scan, incoming, {
        nextCursor: cursorValue(response),
      });
    }
    if (!prefixStillCurrent()) return;
    const result = continuationPrefixScanResult(scan);
    state.continuationPrefix.records = result.records;
    state.continuationPrefix.hydrated = result.status === "complete";
    state.continuationPrefix.windowState = result.status;
    state.continuationPrefix.error = result.error;
  } catch (error) {
    if (!prefixStillCurrent()) return;
    if (error instanceof RequestError && error.status === 401) {
      handleError(error, "이전 대화 기록을 불러오지 못했습니다.");
      return;
    }
    state.continuationPrefix.records = [];
    state.continuationPrefix.windowState = "unavailable";
    state.continuationPrefix.error = (
      error.message
      || "이전 대화의 cutoff 인접 기록 창을 불러오지 못해 prefix를 표시하지 않습니다."
    );
  } finally {
    if (prefixStillCurrent()) {
      state.continuationPrefix.loading = false;
      renderConversation();
    }
  }
}

function currentArchiveContinuationSelection() {
  return {
    archiveEpoch: state.archive.epoch,
    source: {
      run_id: runId(state.archive.selectedRun),
      session_id: sessionId(state.archive.selectedSession),
      snapshot: state.archive.snapshot,
    },
  };
}

async function continueArchivedConversation() {
  const run = state.archive.selectedRun;
  const session = state.archive.selectedSession;
  const recovery = currentContinuationRecovery();
  const retrying = recovery.retry;
  const source = retrying
    ? state.continuationAttempt.source
    : {
        run_id: runId(run),
        session_id: sessionId(session),
        snapshot: state.archive.snapshot,
      };
  const archiveCompleteness = runCompleteness(run).state;
  const eligible = archiveCompleteness === "best_effort";
  const pending = retrying ? recovery : currentContinuationPending();
  const observationReady = observationCanContinue(
    state.observation,
    state.archive.continuationEligibility,
    state.archive.snapshotCursor,
  );
  if (
    (!retrying && state.mode !== "archive")
    || !source.run_id
    || !source.session_id
    || (!pending.retry && !eligible)
    || (
      !pending.retry
      && state.capabilities?.archive?.continuation !== true
    )
    || !state.modelControl.targetAvailable
    || modelTransitionBusy()
    || state.continuing
    || pending.blocked
    || (!retrying && !observationReady)
    || (
      !pending.retry
      && (
        state.archive.snapshotState !== "ready"
        || state.archive.continuationEligibility.state !== "eligible"
      )
    )
  ) return;

  const authEpochCurrent = captureAuthEpoch();
  const attempt = continuationRequestAttempt(state.continuationAttempt, {
    authEpoch: state.authEpoch,
    source,
    createRequestId: () => (
      `continue_${globalThis.crypto.randomUUID().replaceAll("-", "")}`
    ),
  });
  if (attempt === null) return;
  const payload = continuationRequestPayload(attempt);
  if (payload === null) return;
  const failureSelection = {
    archiveEpoch: state.archive.epoch,
    source: { ...source },
  };
  const mutationFence = beginConversationAuthorityMutation();
  let mutationSettled = false;
  state.continuationAttempt = attempt;
  state.continuing = true;
  elements.continueStatus.textContent = "";
  renderConversation();
  try {
    const response = await request("/v1/conversation-continuations", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!settleConversationAuthorityMutation(mutationFence)) return;
    mutationSettled = true;
    if (!authEpochCurrent()) return;
    state.continuationAttempt = continuationAttemptAfter(attempt, { succeeded: true });
    state.conversation = response.conversation;
    state.continuationPrefix = emptyContinuationPrefix();
    syncContinuationPrefix(state.conversation);
    state.retry = null;
    state.continuing = false;
    setMode("active");
    resetLiveRecords();
    renderConversation();
    void hydrateContinuationPrefix();
    startStream();
    elements.messageInput.focus();
    showToast("보존 기록을 문맥으로 사용하는 새 대화를 시작했습니다.");
  } catch (error) {
    if (!mutationSettled) {
      if (!settleConversationAuthorityMutation(mutationFence)) return;
      mutationSettled = true;
    }
    if (!authEpochCurrent()) return;
    state.continuationAttempt = continuationAttemptAfter(attempt, {
      status: error instanceof RequestError ? error.status : null,
      code: error instanceof RequestError ? error.code : null,
    });
    if (error instanceof RequestError && error.status === 401) {
      handleError(error, "보존 기록에서 새 대화를 만들지 못했습니다.");
      return;
    }
    const eligibility = continuationEligibilityAfterTransport(error);
    const selectionStillCurrent = continuationFailureSelectionMatches(
      failureSelection,
      currentArchiveContinuationSelection(),
    );
    if (
      selectionStillCurrent
      && ["ineligible", "not_found"].includes(eligibility.state)
    ) {
      state.archive.continuationEligibility = eligibility;
      elements.continueStatus.textContent = eligibility.reason;
    } else if (selectionStillCurrent) {
      elements.continueStatus.textContent = (
        error.message || "보존 기록에서 새 대화를 만들지 못했습니다."
      );
    } else {
      showToast(
        ["ineligible", "not_found"].includes(eligibility.state)
          ? eligibility.reason
          : error.message || "보존 기록에서 새 대화를 만들지 못했습니다.",
      );
    }
  } finally {
    if (authEpochCurrent()) {
      state.continuing = false;
      renderConversation();
    }
  }
}

function resetArchiveAndReload() {
  if (state.mode === "archive") {
    stopStream();
    resetLiveRecords();
    state.observation = createObservationState();
  }
  const epoch = state.archive.epoch + 1;
  state.archive = emptyArchive(epoch);
  renderSessionCatalog();
  renderConversation();
  return loadRuns();
}

function saveConversationModeViewport() {
  if (conversationViewportIsVisible()) rememberConversationResizeAnchor();
  state.conversationModeViewports[state.mode] = {
    viewport: {
      ...state.conversationViewport,
      itemKeys: [...state.conversationViewport.itemKeys],
      itemRevisions: [...state.conversationViewport.itemRevisions],
      unseenKeys: [...state.conversationViewport.unseenKeys],
    },
    anchor: state.conversationResizeAnchor,
  };
}

function restoreConversationModeViewport(mode) {
  const saved = state.conversationModeViewports[mode];
  state.conversationViewport = {
    ...saved.viewport,
    itemKeys: [...saved.viewport.itemKeys],
    itemRevisions: [...saved.viewport.itemRevisions],
    unseenKeys: [...saved.viewport.unseenKeys],
  };
  state.conversationResizeAnchor = saved.anchor;
}

function syncWorkspaceViewState() {
  elements.workbench.dataset.mode = state.mode;
  elements.workbench.dataset.archiveSurface = state.archiveSurface;
}

function scheduleArchiveFocus(focus) {
  if (!window.matchMedia("(max-width: 980px)").matches || focus === null) return;
  const authEpochCurrent = captureAuthEpoch();
  window.requestAnimationFrame(() => {
    if (!authEpochCurrent() || state.mode !== "archive") return;
    let target = null;
    if (focus === "runs-heading") target = elements.runsHeading;
    else if (focus === "sessions-heading") target = elements.sessionsHeading;
    else if (focus === "archive-back") target = elements.archiveBack;
    else if (focus === "selected-session") {
      elements.archivePanel.scrollTop = state.archiveCatalogScrollTop;
      target = selectedSessionButton() || elements.sessionsHeading;
    }
    if (target?.getClientRects().length > 0) {
      target.focus({ preventScroll: true });
    }
  });
}

function applyArchiveSurface(action, { focus = true } = {}) {
  const view = archiveSurfaceTransition(state.archiveSurface, action);
  state.archiveSurface = view.surface;
  syncWorkspaceViewState();
  if (focus) scheduleArchiveFocus(view.focus);
}

function returnToArchiveCatalog() {
  saveConversationModeViewport();
  applyArchiveSurface({ type: "back" });
}

function setMode(mode) {
  const nextMode = mode === "archive" ? "archive" : "active";
  const modeChanged = nextMode !== state.mode;
  if (modeChanged) {
    saveConversationModeViewport();
    state.mode = nextMode;
    restoreConversationModeViewport(nextMode);
  }
  const archive = state.mode === "archive";
  elements.activeMode.setAttribute("aria-pressed", String(!archive));
  elements.archiveMode.setAttribute("aria-pressed", String(archive));
  elements.continueStatus.textContent = "";
  if (archive) applyArchiveSurface({ type: "enter-archive" });
  else syncWorkspaceViewState();
  renderConversation({ restoreModeViewport: modeChanged });
  if (!modeChanged || state.capabilities === null) return;
  syncModeStream(archive);
}

function handleWorkspaceBreakpoint(event) {
  applyArchiveSurface({ type: "resize" }, { focus: false });
  if (!event.matches) {
    renderConversation({ restoreModeViewport: true });
    return;
  }
  const activeElement = document.activeElement;
  if (state.mode === "active" && elements.archivePanel.contains(activeElement)) {
    const authEpochCurrent = captureAuthEpoch();
    window.requestAnimationFrame(() => {
      if (authEpochCurrent() && state.mode === "active") {
        elements.timelineTitle.focus({ preventScroll: true });
      }
    });
  } else if (
    state.mode === "archive"
    && state.archiveSurface === "catalog"
    && elements.conversationPanel.contains(activeElement)
  ) {
    scheduleArchiveFocus("runs-heading");
  } else if (
    state.mode === "archive"
    && state.archiveSurface === "transcript"
    && elements.archivePanel.contains(activeElement)
  ) {
    scheduleArchiveFocus("archive-back");
  }
}

function profileLabel(id) {
  return state.modelControl.profiles.find((profile) => profile.id === id)?.label || id || "없음";
}

function transitionTiming(transition) {
  if (transition.elapsedMs !== null) return `${(transition.elapsedMs / 1000).toFixed(1)}초`;
  const start = timestampInfo(transition.requestedAt);
  const end = timestampInfo(transition.completedAt || transition.updatedAt);
  if (start.state === "ready" && end.state === "ready" && end.epochMs >= start.epochMs) {
    return `${((end.epochMs - start.epochMs) / 1000).toFixed(1)}초`;
  }
  if (transition.requestedAt) return "측정 중";
  return "요청 없음";
}

function createTransitionTimeNode(value, fallback) {
  const info = timestampInfo(value);
  if (info.state !== "ready") {
    return document.createTextNode(info.raw || fallback);
  }
  const time = createElement("time", "", formatTimestamp(value).text);
  time.dateTime = info.iso;
  time.title = info.raw || info.iso;
  return time;
}

function renderTransitionTimestampCell(field, value) {
  const info = timestampInfo(value);
  const formatted = formatTimestamp(value);
  const timestamp = elements.handoffClock[field];
  timestamp.dataset.state = info.state;
  timestamp.title = info.raw || formatted.title;
  if (info.state === "ready") {
    timestamp.replaceChildren(createTransitionTimeNode(value, "미기록"));
  } else {
    timestamp.textContent = formatted.text;
  }
}

function createTransitionStageRow(key) {
  const item = createElement("li");
  item.dataset.stageKey = key;
  item.append(
    createElement("strong"),
    createElement("span"),
    createElement("small"),
  );
  return item;
}

function updateTransitionStageRow(item, stage) {
  item.children[0].textContent = stage.label;
  const interval = item.children[1];
  interval.replaceChildren();
  for (const [value, fallback, separator] of [
    [stage.startedAt, "시작 미기록", ""],
    [stage.endedAt, "진행 중", " → "],
  ]) {
    if (separator) interval.append(document.createTextNode(separator));
    interval.append(createTransitionTimeNode(value, fallback));
  }
  item.children[2].textContent = (
    stage.durationMs === null ? "소요 시간 미기록" : `${stage.durationMs} ms`
  );
  item.dataset.context = stage.context;
  item.dataset.state = stage.active ? "active" : "complete";
  if (stage.active) item.setAttribute("aria-current", "step");
  else item.removeAttribute("aria-current");
}

function renderLatestStageButton() {
  const { followLatest, unseenCount } = state.handoffViewport;
  elements.handoffLatest.hidden = followLatest || unseenCount === 0;
  elements.handoffLatest.textContent = unseenCount > 0
    ? `새 단계 ${unseenCount}개 · 최신 단계 ↓`
    : "최신 단계 ↓";
}

function renderTransitionTimeline(control) {
  const transition = control.transition;
  const timeline = modelTransitionTimeline(control);
  const stages = handoffStagePresentation({
    ...transition,
    stages: timeline.stages,
  });
  const progress = handoffPhaseProgress({
    ...transition,
    stages: timeline.stages,
  });
  const list = elements.handoffStageList;
  const previousViewport = {
    ...state.handoffViewport,
    followLatest: (
      state.handoffViewport.followLatest
      && isNearTimelineBottom(list)
    ),
  };
  const anchor = previousViewport.followLatest ? null : captureTimelineAnchor(list);

  reconcileKeyedStageRows(list, state.handoffRows, stages, {
    keyOf: (stage, index) => handoffStageKey(transition.operationId, stage, index),
    createRow: (key) => createTransitionStageRow(key),
    updateRow: (item, stage) => updateTransitionStageRow(item, stage),
  });

  const stageKeys = [...list.children].map((item) => item.dataset.stageKey);
  state.handoffViewport = nextTimelineViewport(previousViewport, {
    operationId: transition.operationId,
    stageKeys,
  });
  elements.handoffHistoryEmpty.hidden = stages.length > 0;
  list.hidden = stages.length === 0;
  if (state.handoffViewport.action === "bottom") {
    list.scrollTop = list.scrollHeight;
  } else if (state.handoffViewport.action === "anchor" && anchor) {
    restoreTimelineAnchor(list, anchor);
  }

  renderTransitionTimestampCell("requested", timeline.requestedAt);
  renderTransitionTimestampCell("updated", timeline.updatedAt);
  renderTransitionTimestampCell("completed", timeline.completedAt);
  renderTransitionTimestampCell("switched", timeline.switchedAt);
  elements.handoffFields["overall-duration"].textContent = transitionTiming(transition);
  elements.handoffHistoryLimit.hidden = !timeline.retentionLimitReached;
  renderLatestStageButton();
  return progress;
}

function formatHandoffDuration(durationMs) {
  if (!Number.isFinite(durationMs) || durationMs < 0) return "요청 없음";
  if (durationMs < 1000) return `${Math.round(durationMs)} ms`;
  return `${(durationMs / 1000).toFixed(1)}초`;
}

function updateHandoffFreshness() {
  const freshness = handoffPollFreshness(
    state.modelControlReceivedAt,
    Date.now(),
    modelTransitionBusy(),
  );
  const field = elements.handoffFields.freshness;
  field.dataset.state = freshness.state;
  field.textContent = freshness.text;
  elements.handoffCompactFields.freshness.dataset.state = freshness.state;
  elements.handoffCompactFields.freshness.textContent = freshness.text;
}

function syncHandoffFreshnessTimer() {
  updateHandoffFreshness();
  if (!modelTransitionBusy()) {
    stopModelFreshness();
    return;
  }
  if (state.modelFreshnessTimer === null) {
    state.modelFreshnessTimer = window.setInterval(updateHandoffFreshness, 1000);
  }
}

function renderHandoffMilestones(progress) {
  elements.handoffMilestoneList.dataset.context = progress.context;
  elements.handoffMilestoneList.setAttribute(
    "aria-label",
    progress.context === "recovery"
      ? "새 모델 전환 실패 구간과 이전 모델 복구 상태"
      : "모델 전환 5구간",
  );
  const symbols = {
    complete: "✓",
    active: "●",
    pending: "○",
    failed: "×",
  };
  const stateLabels = {
    complete: "완료",
    active: "진행 중",
    pending: "대기",
    failed: "실패",
  };
  for (const milestone of progress.milestones) {
    const item = elements.handoffMilestones[milestone.id];
    item.dataset.state = milestone.state;
    item.children[0].textContent = symbols[milestone.state];
    item.children[1].textContent = milestone.label;
    item.children[2].textContent = stateLabels[milestone.state];
    if (milestone.state === "active") item.setAttribute("aria-current", "step");
    else item.removeAttribute("aria-current");
  }
}

function renderHandoffDiagnostics(control, progress, outcome) {
  const status = control.transition.status;
  const showRecovery = (
    progress.context === "recovery"
    || outcome.state === "recovering"
    || ["failed_recovered", "failed_unavailable"].includes(status)
  );
  elements.handoffRecovery.hidden = !showRecovery;
  elements.handoffRecovery.dataset.state = progress.recoveryState || outcome.state;
  elements.handoffRecovery.textContent = showRecovery ? outcome.label : "";

  for (const [fieldName, prefix, codeView] of [
    ["error-code", "전환 오류", outcome.error],
    ["rollback-code", "복구 결과", outcome.rollback],
  ]) {
    const field = elements.handoffFields[fieldName];
    field.hidden = codeView === null;
    field.textContent = codeView === null ? "" : `${prefix}: ${codeView.text}`;
  }
  elements.handoffCodes.hidden = outcome.error === null && outcome.rollback === null;
}

function renderHandoffSummary(control, progress, outcome) {
  const transition = control.transition;
  const hasStages = transition.stages.length > 0;
  const totalDuration = transitionTiming(transition);
  const generation = transition.operationGeneration ?? control.generation;
  const availability = outcome.targetAvailable ? "사용 가능" : "사용 불가";
  const currentStage = transition.busy && hasStages
    ? progress.currentStageLabel
    : outcome.label;
  const currentDuration = transition.busy && hasStages
    ? formatHandoffDuration(progress.currentStageDurationMs)
    : "요청 없음";
  const targetAvailability = (
    generation === null ? availability : `${availability} · generation ${generation}`
  );
  elements.handoffFields["current-stage"].textContent = currentStage;
  elements.handoffFields["current-duration"].textContent = currentDuration;
  elements.handoffFields["total-duration"].textContent = totalDuration;
  elements.handoffFields["overall-duration"].textContent = totalDuration;
  elements.handoffFields["target-availability"].dataset.state = outcome.targetAvailable
    ? "available"
    : "unavailable";
  elements.handoffFields["target-availability"].textContent = targetAvailability;
  elements.handoffCompactFields["stage-duration"].textContent = currentDuration;
  elements.handoffCompactFields["total-duration"].textContent = totalDuration;
  elements.handoffCompactFields.target.dataset.state = outcome.targetAvailable
    ? "available"
    : "unavailable";
  elements.handoffCompactFields.target.textContent = targetAvailability;
  syncHandoffFreshnessTimer();
}

function renderHandoffStatus(control, outcome) {
  const announcementKey = control.configured
    ? `configured|${outcome.announcementKey}`
    : "unconfigured";
  elements.handoffStatus.dataset.state = control.configured ? outcome.state : "idle";
  if (state.handoffAnnouncementKey === announcementKey) return;
  state.handoffAnnouncementKey = announcementKey;
  elements.handoffStatus.textContent = control.configured
    ? outcome.label
    : "서버에 모델 프로필 전환 기능이 구성되지 않았습니다.";
}

function renderModelControl() {
  const control = state.modelControl;
  const transition = control.transition;
  const transitionBusy = modelTransitionBusy();
  const selectedBefore = elements.modelProfile.value;
  elements.modelProfile.replaceChildren();

  if (control.profiles.length === 0) {
    const option = createElement("option", "", "모델 제어 미설정");
    option.value = "";
    elements.modelProfile.append(option);
  } else {
    for (const profile of control.profiles) {
      const option = createElement(
        "option",
        "",
        `${profile.label}${profile.description ? ` · ${profile.description}` : ""}`
          + `${profile.available ? "" : " · 사용 불가"}`,
      );
      option.value = profile.id;
      option.disabled = !profile.available;
      elements.modelProfile.append(option);
    }
    const preferred = control.profiles.some((profile) => profile.id === selectedBefore)
      ? selectedBefore
      : control.activeProfileId;
    if (preferred) elements.modelProfile.value = preferred;
  }

  const selected = elements.modelProfile.value;
  elements.handoffFrom.textContent = profileLabel(control.activeProfileId);
  elements.handoffTo.textContent = profileLabel(selected);
  elements.handoffHistoryFrom.textContent = profileLabel(
    transition.fromProfileId || control.activeProfileId,
  );
  elements.handoffHistoryTo.textContent = profileLabel(
    transition.toProfileId || selected,
  );
  const completedHistory = Boolean(transition.operationId) && !transitionBusy;
  elements.handoffHistoryLabels.from.textContent = completedHistory
    ? "전환 전"
    : "기존 모델";
  elements.handoffHistoryLabels.to.textContent = completedHistory
    ? "전환 후"
    : "선택 모델";
  const progress = renderTransitionTimeline(control);
  const outcome = handoffOutcome(control);
  const continuationPending = currentContinuationPending().pending;
  elements.handoffPhase.textContent = transitionBusy && transition.stages.length > 0
    ? progress.currentStageLabel
    : outcome.label;
  renderHandoffSummary(control, progress, outcome);
  renderHandoffMilestones(progress);
  renderHandoffDiagnostics(control, progress, outcome);
  renderHandoffStatus(control, outcome);
  elements.handoffStatus.title = elements.handoffStatus.textContent;
  elements.modelHandoff.dataset.state = outcome.state;
  elements.modelProfile.disabled = !control.configured || transitionBusy || continuationPending;
  elements.requestModelSwitch.disabled = (
    !control.configured
    || transitionBusy
    || continuationPending
    || !selected
    || selected === control.activeProfileId
    || control.profiles.find((profile) => profile.id === selected)?.available === false
  );
  syncModelSwitchDialogControls();
  renderConversation();
}

function scheduleModelPolling() {
  stopModelPolling();
  if (state.capabilities === null) return;
  const authEpochCurrent = captureAuthEpoch();
  const delay = modelTransitionBusy() ? MODEL_BUSY_POLL_MS : MODEL_IDLE_POLL_MS;
  const timer = window.setTimeout(() => {
    if (!authEpochCurrent() || state.modelPollTimer !== timer) return;
    state.modelPollTimer = null;
    void loadModelControl();
  }, delay);
  state.modelPollTimer = timer;
}

async function loadModelControl() {
  if (state.modelRequestInFlight) return;
  const authEpochCurrent = captureAuthEpoch();
  const modelControlEpochCurrent = captureModelControlEpoch();
  state.modelRequestInFlight = true;
  const prior = state.modelControl;
  try {
    const response = await request("/v1/model-control");
    if (!authEpochCurrent() || !modelControlEpochCurrent()) return;
    state.modelControlReceivedAt = Date.now();
    const nextModelControl = normalizeModelControl(response);
    const nextOperationId = nextModelControl.transition.operationId;
    const uncertainAttempt = state.modelSwitchUncertainAttempt;
    const recoveredUncertainSwitch = modelSwitchAttemptMatchesOperation(
      uncertainAttempt,
      nextModelControl,
      state.authEpoch,
    );
    if (recoveredUncertainSwitch) {
      state.modelSwitchUncertainAttempt = null;
      state.modelSwitchObservedOperationId = nextOperationId;
      elements.modelDialogError.textContent = "";
      if (elements.modelDialog.open) elements.modelDialog.close();
      if (nextModelControl.transition.busy) {
        showToast("서버에서 모델 전환이 진행 중임을 확인했습니다.");
      }
    }
    const completedNewOperation = modelTransitionRequiresReconciliation(
      nextModelControl,
      state.modelReconciledOperationId,
    );
    if (completedNewOperation) {
      const terminalOperationId = nextModelControl.transition.operationId;
      const announceCompletion = (
        prior.transition.busy
        && prior.transition.operationId === terminalOperationId
      ) || state.modelSwitchObservedOperationId === terminalOperationId;
      state.modelReconciliationPendingOperationId = terminalOperationId;
      renderModelControl();
      setConnection("busy", "모델 전환 결과 확인 중");
      const terminalFence = beginConversationAuthorityMutation();
      let terminalCurrent = false;
      try {
        await loadConsole({ restartStream: false, auxiliary: false });
      } finally {
        terminalCurrent = settleConversationAuthorityMutation(terminalFence);
      }
      if (
        !terminalCurrent
        || !authEpochCurrent()
        || !modelControlEpochCurrent()
      ) return;
      state.modelReconciledOperationId = terminalOperationId;
      state.modelReconciliationPendingOperationId = "";
      state.modelSwitchObservedOperationId = "";
      state.modelControl = nextModelControl;
      renderModelControl();
      if (recoveredUncertainSwitch) {
        acceptHandoffDrawerOperation(nextOperationId);
      }
      if (nextModelControl.targetAvailable && state.mode === "active") startStream();
      else stopStream();
      setConnection(
        nextModelControl.targetAvailable ? "online" : "offline",
        nextModelControl.targetAvailable ? "Target 연결됨" : "Target 사용 불가",
      );
      const completionFence = currentConversationReadFence();
      await resetArchiveAndReload();
      if (
        !authEpochCurrent()
        || !modelControlEpochCurrent()
        || !modelTransitionReconciliationIsCurrent(
          terminalOperationId,
          state.modelControl,
          conversationReadFenceIsCurrent(completionFence),
        )
      ) return;
      if (announceCompletion) {
        showToast(
          nextModelControl.transition.errorCode || nextModelControl.transition.rollbackCode
          ? "모델 전환이 실패해 이전 상태를 확인했습니다."
          : "새 모델로 안전하게 전환했습니다.",
        );
      }
    } else {
      if (
        nextModelControl.transition.busy
        || nextModelControl.transition.operationId === state.modelReconciledOperationId
      ) {
        state.modelReconciliationPendingOperationId = "";
      }
      state.modelControl = nextModelControl;
      renderModelControl();
      if (recoveredUncertainSwitch) {
        acceptHandoffDrawerOperation(nextOperationId);
      }
    }
  } catch (error) {
    if (!authEpochCurrent() || !modelControlEpochCurrent()) return;
    if (error instanceof RequestError && error.status === 401) {
      showLogin("Operator 세션이 만료되었습니다. 다시 로그인하세요.");
      return;
    }
    if (
      error instanceof RequestError
      && [404, 503].includes(error.status)
      && state.modelSwitchUncertainAttempt === null
    ) {
      state.modelControlReceivedAt = null;
      state.modelControl = emptyModelControl();
      renderModelControl();
    } else {
      state.handoffAnnouncementKey = "";
      elements.handoffStatus.textContent = error.message || "모델 제어 상태를 확인하지 못했습니다.";
    }
  } finally {
    if (authEpochCurrent()) {
      state.modelRequestInFlight = false;
      scheduleModelPolling();
    }
  }
}

function openModelDialog() {
  const selected = elements.modelProfile.value;
  if (
    !selected
    || selected === state.modelControl.activeProfileId
    || modelTransitionBusy()
    || currentContinuationPending().pending
  ) return;
  elements.modelDialogFrom.textContent = profileLabel(state.modelControl.activeProfileId);
  elements.modelDialogTo.textContent = profileLabel(selected);
  elements.modelDialogCopy.textContent = state.conversation
    ? "이 Operator의 모든 활성 대화를 정상 종료하고 Observer 기록 저장을 확인한 뒤 새 모델로 연결합니다."
    : "모든 활성 대화가 없는지 확인하고 현재 모델을 정상 종료한 뒤 새 모델로 연결합니다.";
  elements.modelDialogError.textContent = "";
  elements.modelDialog.showModal();
}

async function requestModelSwitch() {
  const profileId = elements.modelProfile.value;
  const retryPending = modelSwitchRetryPending();
  if (
    !profileId
    || (!retryPending && profileId === state.modelControl.activeProfileId)
    || state.modelSwitchSubmitInFlight
    || (modelTransitionBusy() && !retryPending)
    || currentContinuationPending().pending
  ) return;
  const authEpochCurrent = captureAuthEpoch();
  const attempt = modelSwitchRequestAttempt(state.modelSwitchUncertainAttempt, {
    authEpoch: state.authEpoch,
    profileId,
    baselineOperationId: state.modelControl.transition.operationId,
    createRequestId: () => (
      `switch_${globalThis.crypto.randomUUID().replaceAll("-", "")}`
    ),
  });
  if (attempt === null) {
    elements.modelDialogError.textContent = "안전한 모델 전환 요청 ID를 만들지 못했습니다.";
    return;
  }
  state.modelSwitchUncertainAttempt = attempt;
  state.modelSwitchObservedOperationId = "";
  state.modelSwitchSubmitInFlight = true;
  const modelControlFence = beginModelControlAuthorityMutation();
  let modelControlSettled = false;
  const mutationFence = beginConversationAuthorityMutation();
  let mutationSettled = false;
  elements.modelDialogError.textContent = "";
  renderModelControl();
  try {
    const response = await request("/v1/model-control/transitions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        profile_id: profileId,
        client_request_id: attempt.clientRequestId,
        retire_active_conversations: true,
      }),
    });
    if (!settleModelControlAuthorityMutation(modelControlFence)) return;
    modelControlSettled = true;
    if (!settleConversationAuthorityMutation(mutationFence)) return;
    mutationSettled = true;
    if (!authEpochCurrent()) return;
    state.modelSwitchSubmitInFlight = false;
    state.modelSwitchUncertainAttempt = null;
    state.modelSwitchObservedOperationId = "";
    state.modelControlReceivedAt = Date.now();
    const transition = normalizeModelControl(response);
    const current = state.modelControl;
    state.modelControl = {
      ...transition,
      configured: transition.configured || current.configured,
      profiles: transition.profiles.length > 0 ? transition.profiles : current.profiles,
      activeProfileId: transition.activeProfileId || current.activeProfileId,
      activeManifest: transition.activeManifest || current.activeManifest,
      generation: transition.generation ?? current.generation,
      switchedAt: transition.switchedAt || current.switchedAt,
    };
    elements.modelDialog.close();
    renderModelControl();
    acceptHandoffDrawerOperation(state.modelControl.transition.operationId);
    stopStream();
    setConnection("busy", "모델 전환 중");
    scheduleModelPolling();
  } catch (error) {
    if (!modelControlSettled) {
      if (!settleModelControlAuthorityMutation(modelControlFence)) return;
      modelControlSettled = true;
    }
    if (!mutationSettled) {
      if (!settleConversationAuthorityMutation(mutationFence)) return;
      mutationSettled = true;
    }
    if (!authEpochCurrent()) return;
    state.modelSwitchSubmitInFlight = false;
    if (error instanceof RequestError && error.status === 401) {
      state.modelSwitchUncertainAttempt = null;
      elements.modelDialog.close();
      handleError(error, "모델 전환을 시작하지 못했습니다.");
    } else {
      const uncertain = (
        !(error instanceof RequestError)
        || error.status >= 500
      );
      if (!uncertain) state.modelSwitchUncertainAttempt = null;
      elements.modelDialogError.textContent = uncertain
        ? "응답이 불확실합니다. 서버의 전환 상태를 계속 확인하고 있습니다."
        : error.message || "모델 전환을 시작하지 못했습니다.";
      renderModelControl();
      if (uncertain) scheduleModelPolling();
    }
  } finally {
    if (authEpochCurrent()) {
      state.modelSwitchSubmitInFlight = false;
      syncModelSwitchDialogControls();
    }
  }
}

function syncContinuationRecovery(response) {
  state.continuationAttempt = continuationAttemptFromRecoveryResponse(
    state.continuationAttempt,
    response,
    {
      authEpoch: state.authEpoch,
      locallyInFlight: state.continuing,
    },
  );
}

function conversationStreamIdentity(conversation) {
  const id = conversation?.id;
  return typeof id === "string" && id && id === id.trim() ? id : null;
}

function syncConversationRetry(conversation) {
  const ambiguous = conversationMessages(conversation)
    .findLast((message) => message.status === "ambiguous");
  state.retry = ambiguous
    ? {
        clientMessageId: ambiguous.id || ambiguous.client_message_id,
        content: ambiguous.content,
        message: "실행 결과가 불확실합니다. 같은 요청 ID로만 다시 확인할 수 있습니다.",
      }
    : null;
}

function reconcileAuthenticatedConversation(current) {
  const previousConversation = state.conversation;
  const nextConversation = current?.conversation || null;
  const identityChanged = (
    Boolean(previousConversation) !== Boolean(nextConversation)
    || conversationStreamIdentity(previousConversation)
      !== conversationStreamIdentity(nextConversation)
  );
  state.conversation = nextConversation;
  syncContinuationRecovery(current);
  syncContinuationPrefix(nextConversation);
  syncConversationRetry(nextConversation);
  if (identityChanged) recoverCurrentModeStream();
  else renderConversation();
  void hydrateContinuationPrefix();
}

async function loadConsole({ restartStream = true, auxiliary = true } = {}) {
  const authEpochCurrent = captureAuthEpoch();
  const [capabilities, read] = await Promise.all([
    request("/v1/capabilities"),
    readConversationWithFence(),
  ]);
  if (!authEpochCurrent()) return;
  if (!conversationReadIsCurrent(read)) return;
  const current = read.response;
  state.capabilities = capabilities;
  state.conversation = current.conversation || null;
  syncContinuationRecovery(current);
  syncContinuationPrefix(state.conversation);
  syncConversationRetry(state.conversation);
  showWorkspace();
  renderIdentity();
  applyMessageLimit();
  updateCharacterCount();
  renderConversation();
  void hydrateContinuationPrefix();
  if (restartStream && !modelTransitionBusy()) {
    recoverCurrentModeStream({ restart: true });
  }
  setConnection(modelTransitionBusy() ? "busy" : "online", modelTransitionBusy()
    ? "모델 전환 중"
    : "Target 연결됨");
  if (auxiliary) {
    void loadRuns();
    void loadModelControl();
    scheduleArchivePolling();
  }
}

async function createConversation() {
  if (currentContinuationPending().pending) return;
  elements.newConversationError.textContent = "";
  const seedText = elements.seedInput.value.trim();
  let seed;
  if (seedText) {
    seed = Number(seedText);
    if (!Number.isSafeInteger(seed) || seed < 0 || seed >= 2 ** 31) {
      elements.newConversationError.textContent = "seed는 0 이상 2,147,483,647 이하의 정수여야 합니다.";
      return;
    }
  }

  const authEpochCurrent = captureAuthEpoch();
  const mutationFence = beginConversationAuthorityMutation();
  let mutationSettled = false;
  elements.confirmNewConversation.disabled = true;
  try {
    const payload = seed === undefined ? {} : { seed };
    const result = await request("/v1/conversations", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!settleConversationAuthorityMutation(mutationFence)) return;
    mutationSettled = true;
    if (!authEpochCurrent()) return;
    state.conversation = result.conversation;
    state.continuationPrefix = emptyContinuationPrefix();
    state.retry = null;
    elements.newDialog.close();
    setMode("active");
    renderConversation();
    startStream();
    elements.messageInput.focus();
    showToast("새 대화를 시작했습니다.");
  } catch (error) {
    if (!mutationSettled) {
      if (!settleConversationAuthorityMutation(mutationFence)) return;
      mutationSettled = true;
    }
    if (!authEpochCurrent()) return;
    if (error instanceof RequestError && error.status === 401) {
      elements.newDialog.close();
      handleError(error, "새 대화를 만들지 못했습니다.");
    } else {
      elements.newConversationError.textContent = error.message || "새 대화를 만들지 못했습니다.";
      try {
        const read = await readConversationWithFence();
        if (!authEpochCurrent() || !conversationReadIsCurrent(read)) return;
        const current = read.response;
        state.conversation = current.conversation || null;
        syncContinuationRecovery(current);
        renderConversation();
        recoverCurrentModeStream();
      } catch (syncError) {
        if (!authEpochCurrent()) return;
        if (syncError instanceof RequestError && syncError.status === 401) {
          elements.newDialog.close();
          handleError(syncError, "Operator 세션이 만료되었습니다.");
        }
      }
    }
  } finally {
    if (authEpochCurrent()) {
      elements.confirmNewConversation.disabled = currentContinuationPending().pending;
    }
  }
}

function newClientMessageId() {
  return `message_${globalThis.crypto.randomUUID().replaceAll("-", "")}`;
}

async function sendCurrentMessage({ retry = false } = {}) {
  if (retry ? !conversationIsIdle() : !conversationCanSend()) return;
  const content = retry ? state.retry?.content : elements.messageInput.value.trim();
  const clientMessageId = retry ? state.retry?.clientMessageId : newClientMessageId();
  if (!content || !clientMessageId) return;

  const authEpochCurrent = captureAuthEpoch();
  const mutationFence = beginConversationAuthorityMutation();
  const conversationId = state.conversation.id;
  let mutationSettled = false;
  state.sending = true;
  state.retry = null;
  if (!retry) {
    elements.messageInput.value = "";
    updateCharacterCount();
  }
  renderConversation();
  scrollConversation();
  setConnection("busy", "Target 실행 중");
  setLiveStatus("running", "실행 중");

  try {
    if (!retry) {
      void hydrateServerMessage({
        authEpochCurrent,
        mutationFence,
        conversationId,
        clientMessageId,
      });
    }
    await request(
      `/v1/conversations/${encodeURIComponent(conversationId)}/messages`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ client_message_id: clientMessageId, content, retry }),
      },
    );
    if (!settleConversationAuthorityMutation(mutationFence)) return;
    mutationSettled = true;
    if (!authEpochCurrent()) return;
    state.retry = null;
    await loadConsole({ restartStream: false, auxiliary: false });
    if (!authEpochCurrent()) return;
  } catch (error) {
    if (!mutationSettled) {
      if (!settleConversationAuthorityMutation(mutationFence)) return;
      mutationSettled = true;
    }
    if (!authEpochCurrent()) return;
    if (error instanceof RequestError && error.details.retryable === true) {
      state.retry = {
        clientMessageId,
        content,
        message: "실행 결과가 불확실합니다. 같은 요청 ID로만 다시 확인할 수 있습니다.",
      };
    } else {
      handleError(error, "메시지를 전송하지 못했습니다.");
    }
    if (!authEpochCurrent()) return;
    try {
      const read = await readConversationWithFence();
      if (!authEpochCurrent() || !conversationReadIsCurrent(read)) return;
      const current = read.response;
      state.conversation = current.conversation || state.conversation;
      syncContinuationRecovery(current);
    } catch {
      if (!authEpochCurrent()) return;
      // The primary error remains the useful one.
    }
  } finally {
    if (authEpochCurrent()) {
      state.sending = false;
      if (state.capabilities !== null) {
        renderConversation();
        scrollConversation();
        setConnection("online", "Target 연결됨");
        restoreLiveStatus();
        if (elements.messageInput.disabled === false) elements.messageInput.focus();
      }
    }
  }
}

function messageMaxChars() {
  const value = state.capabilities?.message?.max_chars;
  return Number.isSafeInteger(value) && value > 0 ? value : DEFAULT_MESSAGE_MAX_CHARS;
}

function applyMessageLimit() {
  const limit = messageMaxChars();
  elements.messageInput.maxLength = limit;
  return limit;
}

function updateCharacterCount() {
  const count = elements.messageInput.value.length;
  const limit = messageMaxChars();
  elements.characterCount.textContent = (
    `${count.toLocaleString("ko-KR")} / ${limit.toLocaleString("ko-KR")}`
  );
  elements.sendMessage.disabled = !conversationCanSend() || !elements.messageInput.value.trim();
  updateComposerHint();
}

function openNewDialog() {
  if (
    conversationIsRunning()
    || modelTransitionBusy()
    || currentContinuationPending().pending
  ) return;
  const authEpochCurrent = captureAuthEpoch();
  elements.seedInput.value = "";
  elements.newConversationError.textContent = "";
  elements.newDialog.showModal();
  window.requestAnimationFrame(() => {
    if (authEpochCurrent()) elements.seedInput.focus();
  });
}

function openDrawer(view, invoker) {
  const transition = detailDrawerTransition(
    { view: state.drawerView, invoker: state.drawerReturnFocus },
    { type: "open", view, invoker },
  );
  if (transition.state.view === null) return;
  state.drawerView = transition.state.view;
  state.drawerReturnFocus = transition.state.invoker;
  const handoff = state.drawerView === "handoff";
  elements.handoffDetailPanel.hidden = !handoff;
  elements.environmentDetailPanel.hidden = handoff;
  elements.drawerKicker.textContent = handoff ? "MODEL HANDOFF" : "PATH-FREE MANIFEST";
  elements.drawerTitle.textContent = handoff ? "모델 전환 진행 상세" : "Target 환경 상세";
  if (!elements.detailDrawer.open) elements.detailDrawer.showModal();
  const authEpochCurrent = captureAuthEpoch();
  window.requestAnimationFrame(() => {
    if (
      !authEpochCurrent()
      || !elements.detailDrawer.open
      || state.drawerView !== view
    ) return;
    elements.drawerTitle.focus({ preventScroll: true });
    if (handoff && state.handoffViewport.followLatest) {
      elements.handoffStageList.scrollTop = elements.handoffStageList.scrollHeight;
    }
  });
}

function openEnvironmentDrawer(invoker) {
  const manifest = state.mode === "archive"
    ? runManifest(state.archive.selectedRun)
    : currentManifest();
  if (!manifest) return;
  elements.detailJson.textContent = safeJson(manifest);
  openDrawer("environment", invoker);
}

function closeDrawer({ restoreFocus = true } = {}) {
  const closingView = state.drawerView;
  if (restoreFocus && closingView === "handoff") {
    state.handoffDrawer = handoffDrawerAutoOpen(state.handoffDrawer, {
      type: "dismissed",
      operationId: state.modelControl.transition.operationId,
    }).state;
  }
  const transition = detailDrawerTransition(
    { view: state.drawerView, invoker: state.drawerReturnFocus },
    { type: "close", restoreFocus },
  );
  state.drawerView = transition.state.view;
  state.drawerReturnFocus = transition.state.invoker;
  if (elements.detailDrawer.open) elements.detailDrawer.close();
  const focusTarget = transition.restoreFocus;
  if (
    focusTarget?.isConnected
    && focusTarget.disabled !== true
    && focusTarget.getClientRects().length > 0
    && !focusTarget.closest("[hidden]")
  ) {
    focusTarget.focus({ preventScroll: true });
  }
}

function acceptHandoffDrawerOperation(operationId) {
  const transition = handoffDrawerAutoOpen(state.handoffDrawer, {
    type: "accepted",
    operationId,
  });
  state.handoffDrawer = transition.state;
  if (transition.open) {
    openDrawer("handoff", elements.openHandoffDetail);
  }
}

elements.loginForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const authMutation = authSessionMutation.begin();
  if (authMutation === null) return;
  syncAuthMutationControls();
  try {
    advanceAuthEpoch();
    const authEpochCurrent = captureAuthEpoch();
    stopStream();
    stopModelPolling();
    stopArchivePolling();
    elements.loginError.textContent = "";
    try {
      await request("/v1/auth/session", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: elements.operatorToken.value }),
      });
      if (!authEpochCurrent()) return;
      elements.operatorToken.value = "";
      await loadConsole();
    } catch (error) {
      if (!authEpochCurrent()) return;
      elements.loginError.textContent = error.message || "인증하지 못했습니다.";
    }
  } finally {
    if (authSessionMutation.end(authMutation)) syncAuthMutationControls();
  }
});

elements.logout.addEventListener("click", async () => {
  const authMutation = authSessionMutation.begin();
  if (authMutation === null) return;
  syncAuthMutationControls();
  try {
    advanceAuthEpoch();
    const authEpochCurrent = captureAuthEpoch();
    stopStream();
    stopModelPolling();
    stopArchivePolling();
    cancelLiveRender();
    setConnection("busy", "로그아웃 중");
    try {
      await request("/v1/auth/session", { method: "DELETE" });
    } catch (error) {
      if (!authEpochCurrent()) return;
      if (!(error instanceof RequestError && error.status === 401)) {
        handleError(error, "로그아웃하지 못했습니다.");
        state.sending = false;
        resetAsyncControls();
        try {
          await loadConsole();
        } catch (reloadError) {
          if (!authEpochCurrent()) return;
          handleError(reloadError, "Operator 상태를 다시 불러오지 못했습니다.");
        }
        return;
      }
    }
    if (!authEpochCurrent()) return;
    showLogin();
  } finally {
    if (authSessionMutation.end(authMutation)) syncAuthMutationControls();
  }
});

elements.activeMode.addEventListener("click", () => setMode("active"));
elements.archiveMode.addEventListener("click", () => setMode("archive"));
elements.archiveBack.addEventListener("click", returnToArchiveCatalog);
elements.refreshArchive.addEventListener("click", () => {
  void resetArchiveAndReload();
});
elements.loadMoreRuns.addEventListener("click", () => {
  void loadRuns({ append: true });
});
elements.loadMoreSessions.addEventListener("click", () => {
  void loadSessions({ append: true });
});
elements.loadMoreEvents.addEventListener("click", () => {
  void loadEvents({ append: true });
});
elements.continueConversation.addEventListener("click", () => {
  void continueArchivedConversation();
});
elements.conversationScroll.addEventListener("scroll", () => {
  const followLatest = isNearConversationBottom();
  state.conversationViewport = {
    ...state.conversationViewport,
    followLatest,
    unseenCount: followLatest ? 0 : state.conversationViewport.unseenCount,
    unseenKeys: followLatest ? [] : state.conversationViewport.unseenKeys,
  };
  rememberConversationResizeAnchor();
  renderConversationLatest();
});
elements.conversationLatest.addEventListener("click", () => {
  state.conversationViewport = {
    ...state.conversationViewport,
    followLatest: true,
    unseenCount: 0,
    unseenKeys: [],
  };
  elements.conversationScroll.focus({ preventScroll: true });
  elements.conversationScroll.scrollTop = elements.conversationScroll.scrollHeight;
  state.conversationResizeAnchor = null;
  renderConversationLatest();
});

elements.newConversation.addEventListener("click", openNewDialog);
elements.emptyNewConversation.addEventListener("click", openNewDialog);
elements.newConversationForm.addEventListener("submit", (event) => {
  event.preventDefault();
  void createConversation();
});
elements.cancelNewConversation.addEventListener("click", () => elements.newDialog.close());

elements.composer.addEventListener("submit", (event) => {
  event.preventDefault();
  void sendCurrentMessage();
});
elements.messageInput.addEventListener("input", updateCharacterCount);
elements.messageInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    elements.composer.requestSubmit();
  }
});
elements.retryMessageButton.addEventListener("click", () => {
  void sendCurrentMessage({ retry: true });
});

elements.modelProfile.addEventListener("change", renderModelControl);
elements.requestModelSwitch.addEventListener("click", openModelDialog);
elements.openHandoffDetail.addEventListener("click", () => {
  openDrawer("handoff", elements.openHandoffDetail);
});
elements.handoffStageList.addEventListener("scroll", () => {
  const followLatest = isNearTimelineBottom(elements.handoffStageList);
  state.handoffViewport = {
    ...state.handoffViewport,
    followLatest,
    unseenCount: followLatest ? 0 : state.handoffViewport.unseenCount,
  };
  renderLatestStageButton();
});
elements.handoffLatest.addEventListener("click", () => {
  state.handoffViewport = {
    ...state.handoffViewport,
    followLatest: true,
    unseenCount: 0,
  };
  elements.handoffStageList.focus({ preventScroll: true });
  elements.handoffStageList.scrollTop = elements.handoffStageList.scrollHeight;
  renderLatestStageButton();
});
elements.modelSwitchForm.addEventListener("submit", (event) => {
  event.preventDefault();
  void requestModelSwitch();
});
elements.cancelModelSwitch.addEventListener("click", () => {
  if (
    state.modelSwitchSubmitInFlight
    || state.modelSwitchUncertainAttempt !== null
  ) return;
  elements.modelDialog.close();
});
elements.modelDialog.addEventListener("cancel", (event) => {
  if (
    state.modelSwitchSubmitInFlight
    || state.modelSwitchUncertainAttempt !== null
  ) {
    event.preventDefault();
  }
});

elements.environmentDetail.addEventListener("click", () => {
  openEnvironmentDrawer(elements.environmentDetail);
});
elements.conversationEnvironmentDetail.addEventListener("click", () => {
  openEnvironmentDrawer(elements.conversationEnvironmentDetail);
});
elements.chatFocusToggle.addEventListener("click", () => {
  setChatFocus(!state.chatFocus);
});
elements.closeDetail.addEventListener("click", () => closeDrawer());
elements.detailDrawer.addEventListener("cancel", (event) => {
  event.preventDefault();
  closeDrawer();
});
elements.detailDrawer.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  event.preventDefault();
  event.stopPropagation();
  closeDrawer();
});
elements.detailDrawer.addEventListener("click", (event) => {
  const bounds = elements.detailDrawer.getBoundingClientRect();
  const outsidePanel = (
    event.clientX < bounds.left
    || event.clientX > bounds.right
    || event.clientY < bounds.top
    || event.clientY > bounds.bottom
  );
  if (outsidePanel) closeDrawer();
});
elements.copyDetail.addEventListener("click", async () => {
  const authEpochCurrent = captureAuthEpoch();
  try {
    await navigator.clipboard.writeText(elements.detailJson.textContent);
    if (!authEpochCurrent()) return;
    showToast("환경 정보를 복사했습니다.");
  } catch {
    if (!authEpochCurrent()) return;
    showToast("클립보드에 복사하지 못했습니다.");
  }
});

window.addEventListener("pageshow", probeAuthentication);
window.addEventListener("focus", probeAuthentication);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") probeAuthentication();
});
document.addEventListener("keydown", (event) => {
  if (
    event.key !== "Escape"
    || !state.chatFocus
    || elements.workspace.hidden
    || document.querySelector("dialog[open]")
  ) return;
  event.preventDefault();
  setChatFocus(false);
});

const conversationResizeObserver = new ResizeObserver(
  scheduleConversationResizeRestore,
);
conversationResizeObserver.observe(elements.conversationViewport);
conversationResizeObserver.observe(elements.composer);
const narrowWorkspaceMedia = window.matchMedia("(max-width: 980px)");
narrowWorkspaceMedia.addEventListener("change", handleWorkspaceBreakpoint);

syncChatFocusPresentation({ layoutActive: false });
setMode("active");
updateCharacterCount();
renderModelControl();
const initialAuthEpochCurrent = captureAuthEpoch();
loadConsole().catch((error) => {
  if (!initialAuthEpochCurrent()) return;
  if (error instanceof RequestError && error.status === 401) showLogin();
  else showLogin(error.message || "Operator Gateway에 연결하지 못했습니다.");
});
