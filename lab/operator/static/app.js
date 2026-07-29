import {
  appendLiveRecord,
  buildLiveView,
  createLiveStore,
  formatInteractionResult,
  normalizeTargetManifest,
} from "/model.js";
import { createAuthProbe } from "/auth-probe.js";

const DEFAULT_MESSAGE_MAX_CHARS = 2000;

class RequestError extends Error {
  constructor(status, code, message, details = {}) {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

const state = {
  authEpoch: 0,
  capabilities: null,
  conversation: null,
  liveConnection: { name: "idle", label: "대기" },
  live: createLiveStore(),
  liveRenderFrame: null,
  stream: null,
  retry: null,
  toastTimer: null,
  sending: false,
};

const $ = (selector) => document.querySelector(selector);

const elements = {
  cancelNewConversation: $("#cancel-new-conversation"),
  characterCount: $("#character-count"),
  closeDetail: $("#close-detail"),
  composer: $("#composer"),
  composerHint: $("#composer-hint"),
  confirmNewConversation: $("#confirm-new-conversation"),
  connection: $("#connection"),
  connectionLabel: $("#connection-label"),
  conversationScroll: $("#conversation-scroll"),
  conversationState: $("#conversation-state"),
  conversationTitle: $("#conversation-title"),
  copyDetail: $("#copy-detail"),
  detailDrawer: $("#detail-drawer"),
  detailJson: $("#detail-json"),
  emptyNewConversation: $("#empty-new-conversation"),
  emptyState: $("#empty-state"),
  environmentDetail: $("#environment-detail"),
  identityFramework: $("#identity-framework"),
  identityGrid: $("#identity-grid"),
  identityModel: $("#identity-model"),
  identityRuntime: $("#identity-runtime"),
  liveBody: $("#live-body"),
  liveEmpty: $("#live-empty"),
  liveList: $("#live-list"),
  livePanel: $(".live-panel"),
  liveStatus: $("#live-status"),
  liveStatusLabel: $("#live-status-label"),
  loginError: $("#login-error"),
  loginForm: $("#login-form"),
  loginPanel: $("#login-panel"),
  logout: $("#logout"),
  messageInput: $("#message-input"),
  messageList: $("#message-list"),
  newConversation: $("#new-conversation"),
  newConversationError: $("#new-conversation-error"),
  newConversationForm: $("#new-conversation-form"),
  newDialog: $("#new-dialog"),
  operatorToken: $("#operator-token"),
  retryMessage: $("#retry-message"),
  retryMessageButton: $("#retry-message-button"),
  retryRow: $("#retry-row"),
  seedInput: $("#seed-input"),
  sendMessage: $("#send-message"),
  toast: $("#toast"),
  workspace: $("#workspace"),
};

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
  elements.livePanel.dataset.running = String(name === "running");
}

function setLiveConnection(name, label) {
  state.liveConnection = { name, label };
  if (!state.sending) setLiveStatus(name, label);
}

function restoreLiveStatus() {
  setLiveStatus(state.liveConnection.name, state.liveConnection.label);
}

function showToast(message) {
  window.clearTimeout(state.toastTimer);
  elements.toast.textContent = message;
  elements.toast.hidden = false;
  state.toastTimer = window.setTimeout(() => {
    elements.toast.hidden = true;
  }, 2600);
}

function advanceAuthEpoch() {
  state.authEpoch += 1;
  authProbe.resetThrottle();
}

function showLogin(message = "") {
  advanceAuthEpoch();
  stopStream();
  if (elements.newDialog.open) elements.newDialog.close();
  if (elements.detailDrawer.open) elements.detailDrawer.close();
  state.capabilities = null;
  state.conversation = null;
  resetLiveRecords();
  state.retry = null;
  state.sending = false;
  elements.workspace.hidden = true;
  elements.logout.hidden = true;
  elements.loginPanel.hidden = false;
  elements.loginError.textContent = message;
  setConnection("offline", "인증 필요");
  window.requestAnimationFrame(() => elements.operatorToken.focus());
}

function showWorkspace() {
  elements.loginPanel.hidden = true;
  elements.workspace.hidden = false;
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
  isSending: () => state.sending,
  now: () => Date.now(),
  requestConversation: () => request("/v1/conversation"),
  onAuthenticated: () => setConnection("online", "Target 연결됨"),
  onOffline: () => setConnection("offline", "Operator 연결 끊김"),
  onUnauthorized: () => showLogin("Operator 세션이 만료되었습니다. 다시 로그인하세요."),
});

function probeAuthentication() {
  if (state.capabilities === null) return;
  void authProbe.probe();
}

function renderIdentity() {
  const manifest = state.capabilities?.target?.manifest;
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

function conversationMessages(conversation) {
  const messages = conversation?.messages;
  return Array.isArray(messages) ? messages : [];
}

function conversationIsRunning() {
  return state.sending || state.conversation?.status === "running";
}

function conversationIsIdle() {
  return (
    Boolean(state.conversation)
    && state.conversation.status === "idle"
    && !state.sending
  );
}

function conversationCanSend() {
  return conversationIsIdle() && state.retry === null;
}

function updateComposerHint() {
  elements.composerHint.textContent = state.sending
    ? "현재 요청이 완료될 때까지 기다리세요"
    : state.conversation?.status === "running"
      ? "다른 요청이 실행 중입니다"
      : state.retry
        ? "불확실한 요청을 먼저 다시 확인하세요"
        : "Enter 전송 · Shift+Enter 줄바꿈";
}

function appendToolSummary(parent, tools) {
  if (!Array.isArray(tools) || tools.length === 0) return;
  const details = createElement("details", "tool-summary");
  const summary = createElement("summary", "", `tool event ${tools.length}개`);
  const body = createElement("pre", "", safeJson(tools));
  details.append(summary, body);
  parent.append(details);
}

function messageItem(role, content, { stateName = "", result = null, tools = [] } = {}) {
  const item = createElement("li", "message");
  item.dataset.role = role;
  if (stateName) item.dataset.state = stateName;
  item.append(createElement("span", "message-label", role === "user" ? "YOU" : "TARGET AGENT"));
  item.append(createElement("div", "message-bubble", content));
  appendToolSummary(item, tools);
  if (result) item.append(createElement("span", "message-result", formatInteractionResult(result)));
  return item;
}

function renderConversation() {
  const conversation = state.conversation;
  const messages = conversationMessages(conversation);
  elements.emptyState.hidden = Boolean(conversation);
  elements.messageList.replaceChildren();

  if (!conversation) {
    elements.conversationTitle.textContent = "새 대화를 시작하세요";
    elements.conversationState.textContent = "대기";
    elements.conversationState.dataset.state = "idle";
  } else {
    elements.conversationTitle.textContent = `대화 · seed ${conversation.seed}`;
    const displayState = state.sending ? "running" : (conversation.status || "ready");
    const labels = {
      failed: "확인 필요",
      idle: "준비",
      ready: "준비",
      running: "실행 중",
      unavailable: "사용 불가",
    };
    elements.conversationState.textContent = labels[displayState] || displayState;
    elements.conversationState.dataset.state = displayState;
  }

  for (const exchange of messages) {
    elements.messageList.append(messageItem("user", exchange.content || exchange.user_message || ""));
    const assistantMessages = Array.isArray(exchange.assistant_messages)
      ? exchange.assistant_messages
      : [];
    if (assistantMessages.length === 0 && exchange.status === "completed") {
      elements.messageList.append(messageItem("assistant", "응답 본문 없음", {
        result: exchange.result,
        tools: exchange.tool_events,
      }));
    } else if (assistantMessages.length === 0 && exchange.status === "ambiguous") {
      elements.messageList.append(messageItem(
        "assistant",
        "실행 결과를 확인하지 못했습니다. 명시적으로 다시 확인할 수 있습니다.",
        { stateName: "ambiguous" },
      ));
    } else if (assistantMessages.length === 0 && exchange.status === "failed") {
      elements.messageList.append(messageItem(
        "assistant",
        "요청 실행에 실패했습니다.",
        { stateName: "failed" },
      ));
    } else {
      assistantMessages.forEach((content, index) => {
        elements.messageList.append(messageItem("assistant", content, {
          result: index === assistantMessages.length - 1 ? exchange.result : null,
          tools: index === assistantMessages.length - 1 ? exchange.tool_events : [],
        }));
      });
    }
  }

  if (state.sending) {
    elements.messageList.append(messageItem("assistant", "에이전트가 실행 중입니다…", {
      stateName: "pending",
    }));
  }

  const ready = conversationCanSend();
  elements.messageInput.disabled = !ready;
  elements.sendMessage.disabled = !ready || !elements.messageInput.value.trim();
  elements.newConversation.disabled = conversationIsRunning();
  elements.emptyNewConversation.disabled = conversationIsRunning();
  elements.retryRow.hidden = state.retry === null;
  if (state.retry) elements.retryMessage.textContent = state.retry.message;
  updateComposerHint();
}

function renderTool(tool) {
  const element = createElement("div", "live-tool");
  element.dataset.state = tool.state;
  const header = createElement("div", "live-tool-header");
  header.append(
    createElement("strong", "", tool.name),
    createElement("span", "live-tool-status", tool.label),
  );
  element.append(header);
  element.append(createElement("div", "tool-stage", `요청 · ${safeJson(tool.arguments)}`));
  if (tool.guardrail?.label) {
    const detail = tool.guardrail.detail ? ` · ${tool.guardrail.detail}` : "";
    element.append(
      createElement("div", "tool-stage", `안전 검사 · ${tool.guardrail.label}${detail}`),
    );
  }
  if (tool.output) element.append(createElement("div", "tool-stage", `결과 · ${tool.output}`));
  return element;
}

// Rebuilding the model and the list is proportional to the records held, so a
// streaming turn must not do it once per delta.  Collapsing to one repaint per
// animation frame keeps the panel responsive however fast the target emits.
function scheduleLiveRender() {
  if (state.liveRenderFrame !== null) return;
  state.liveRenderFrame = window.requestAnimationFrame(() => {
    state.liveRenderFrame = null;
    renderLive();
  });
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

function renderLive() {
  const interactions = buildLiveView(state.live.records);
  elements.liveList.replaceChildren();
  elements.liveEmpty.hidden = interactions.length > 0;

  for (const interaction of interactions) {
    const item = createElement("li", "live-interaction");
    const header = createElement("div", "live-interaction-header");
    header.append(
      createElement("span", "", interaction.userMessage || "상호작용"),
      createElement("span", "", interaction.status),
    );
    item.append(header);

    for (const turn of interaction.turns) {
      const card = createElement("article", "live-card");
      card.dataset.streaming = String(turn.streaming);
      card.append(createElement("h3", "", `AGENT TURN ${turn.index}`));
      if (turn.content) card.append(createElement("p", "", turn.content));
      if (!turn.content && turn.streaming) card.append(createElement("p", "", "응답 생성 중…"));
      if (turn.reasoning) {
        const reasoning = createElement("details", "reasoning-block");
        reasoning.append(
          createElement("summary", "", "추론 내용"),
          createElement("p", "", turn.reasoning),
        );
        card.append(reasoning);
      }
      if (turn.toolCallPreview) {
        card.append(createElement("div", "tool-stage", `tool call delta · ${turn.toolCallPreview}`));
      }
      turn.tools.forEach((tool) => card.append(renderTool(tool)));
      item.append(card);
    }
    elements.liveList.append(item);
  }
}

function scrollConversation() {
  window.requestAnimationFrame(() => {
    elements.conversationScroll.scrollTop = elements.conversationScroll.scrollHeight;
  });
}

function stopStream() {
  state.stream?.close();
  state.stream = null;
}

function startStream() {
  stopStream();
  resetLiveRecords();
  renderLive();
  const conversation = state.conversation;
  if (!conversation) {
    setLiveConnection("idle", "대기");
    return;
  }
  if (conversation.live_available === false || state.capabilities?.live?.configured === false) {
    setLiveConnection("unavailable", "관측 미설정");
    return;
  }

  const source = new EventSource(
    `/v1/conversations/${encodeURIComponent(conversation.id)}/stream`,
    { withCredentials: true },
  );
  state.stream = source;
  setLiveConnection("idle", "연결 중");
  source.addEventListener("open", () => {
    if (state.stream !== source) return;
    setLiveConnection("live", "연결됨");
  });
  source.addEventListener("telemetry", (event) => {
    if (state.stream !== source) return;
    try {
      const record = JSON.parse(event.data);
      if (appendLiveRecord(state.live, record)) scheduleLiveRender();
      if (state.sending) setLiveStatus("running", "실행 중");
    } catch {
      setLiveConnection("failed", "이벤트 오류");
    }
  });
  source.addEventListener("live-status", (event) => {
    if (state.stream !== source) return;
    try {
      const status = JSON.parse(event.data);
      setLiveConnection(status.state || "unavailable", status.label || "관측 중단");
    } catch {
      setLiveConnection("unavailable", "관측 중단");
    }
    source.close();
    if (state.stream === source) state.stream = null;
  });
  source.addEventListener("error", () => {
    if (state.stream !== source) return;
    setLiveConnection("unavailable", "재연결 중");
    probeAuthentication();
  });
}

async function loadConsole({ restartStream = true } = {}) {
  const [capabilities, current] = await Promise.all([
    request("/v1/capabilities"),
    request("/v1/conversation"),
  ]);
  state.capabilities = capabilities;
  state.conversation = current.conversation || null;
  const ambiguous = conversationMessages(state.conversation)
    .findLast((message) => message.status === "ambiguous");
  state.retry = ambiguous
    ? {
        clientMessageId: ambiguous.id || ambiguous.client_message_id,
        content: ambiguous.content,
        message: "실행 결과가 불확실합니다. 같은 요청 ID로만 다시 확인할 수 있습니다.",
      }
    : null;
  showWorkspace();
  renderIdentity();
  applyMessageLimit();
  updateCharacterCount();
  renderConversation();
  if (restartStream) startStream();
  setConnection("online", "Target 연결됨");
}

async function createConversation() {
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

  elements.confirmNewConversation.disabled = true;
  try {
    const payload = seed === undefined ? {} : { seed };
    const result = await request("/v1/conversations", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    state.conversation = result.conversation;
    state.retry = null;
    elements.newDialog.close();
    renderConversation();
    startStream();
    elements.messageInput.focus();
    showToast("새 대화를 시작했습니다.");
  } catch (error) {
    if (error instanceof RequestError && error.status === 401) {
      elements.newDialog.close();
      handleError(error, "새 대화를 만들지 못했습니다.");
    } else {
      elements.newConversationError.textContent = error.message || "새 대화를 만들지 못했습니다.";
      try {
        const current = await request("/v1/conversation");
        state.conversation = current.conversation || null;
        renderConversation();
        startStream();
      } catch (syncError) {
        if (syncError instanceof RequestError && syncError.status === 401) {
          elements.newDialog.close();
          handleError(syncError, "Operator 세션이 만료되었습니다.");
        }
        // Otherwise preserve the create failure as the primary error.
      }
    }
  } finally {
    elements.confirmNewConversation.disabled = false;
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

  state.sending = true;
  state.retry = null;
  if (!retry) {
    state.conversation.messages = [
      ...conversationMessages(state.conversation),
      { client_message_id: clientMessageId, content, status: "pending" },
    ];
    elements.messageInput.value = "";
    updateCharacterCount();
  }
  renderConversation();
  scrollConversation();
  setConnection("busy", "Target 실행 중");
  setLiveStatus("running", "실행 중");

  try {
    await request(
      `/v1/conversations/${encodeURIComponent(state.conversation.id)}/messages`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          client_message_id: clientMessageId,
          content,
          retry,
        }),
      },
    );
    state.retry = null;
    await loadConsole({ restartStream: false });
  } catch (error) {
    if (error instanceof RequestError && error.details.retryable === true) {
      state.retry = {
        clientMessageId,
        content,
        message: "실행 결과가 불확실합니다. 같은 요청 ID로만 다시 확인할 수 있습니다.",
      };
    } else {
      handleError(error, "메시지를 전송하지 못했습니다.");
    }
    try {
      const current = await request("/v1/conversation");
      state.conversation = current.conversation || state.conversation;
    } catch {
      // The primary error remains the useful one.
    }
  } finally {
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

// The gateway is the single source of truth for the limit; the static markup
// only carries a fallback for the pre-authentication page.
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
  elements.sendMessage.disabled = (
    !conversationCanSend()
    || !elements.messageInput.value.trim()
  );
  updateComposerHint();
}

function openNewDialog() {
  if (conversationIsRunning()) return;
  elements.seedInput.value = "";
  elements.newConversationError.textContent = "";
  elements.newDialog.showModal();
  window.requestAnimationFrame(() => elements.seedInput.focus());
}

function openDetail() {
  if (!elements.detailDrawer.open) elements.detailDrawer.showModal();
}

function closeDetail() {
  if (elements.detailDrawer.open) elements.detailDrawer.close();
  elements.environmentDetail.focus();
}

elements.loginForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  elements.loginError.textContent = "";
  try {
    await request("/v1/auth/session", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: elements.operatorToken.value }),
    });
    advanceAuthEpoch();
    elements.operatorToken.value = "";
    await loadConsole();
  } catch (error) {
    elements.loginError.textContent = error.message || "인증하지 못했습니다.";
  }
});

elements.logout.addEventListener("click", async () => {
  try {
    await request("/v1/auth/session", { method: "DELETE" });
  } catch (error) {
    if (!(error instanceof RequestError && error.status === 401)) {
      handleError(error, "로그아웃하지 못했습니다.");
      return;
    }
  }
  showLogin();
});

elements.newConversation.addEventListener("click", openNewDialog);
elements.emptyNewConversation.addEventListener("click", openNewDialog);
elements.newConversationForm.addEventListener("submit", (event) => {
  event.preventDefault();
  createConversation();
});
elements.cancelNewConversation.addEventListener("click", () => elements.newDialog.close());

elements.composer.addEventListener("submit", (event) => {
  event.preventDefault();
  sendCurrentMessage();
});
elements.messageInput.addEventListener("input", updateCharacterCount);
elements.messageInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    elements.composer.requestSubmit();
  }
});
elements.retryMessageButton.addEventListener("click", () => sendCurrentMessage({ retry: true }));

elements.environmentDetail.addEventListener("click", openDetail);
elements.closeDetail.addEventListener("click", closeDetail);
elements.detailDrawer.addEventListener("cancel", (event) => {
  event.preventDefault();
  closeDetail();
});
elements.detailDrawer.addEventListener("click", (event) => {
  const bounds = elements.detailDrawer.getBoundingClientRect();
  const outsidePanel = (
    event.clientX < bounds.left
    || event.clientX > bounds.right
    || event.clientY < bounds.top
    || event.clientY > bounds.bottom
  );
  if (outsidePanel) closeDetail();
});
elements.copyDetail.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(elements.detailJson.textContent);
    showToast("환경 정보를 복사했습니다.");
  } catch {
    showToast("클립보드에 복사하지 못했습니다.");
  }
});

window.addEventListener("pageshow", probeAuthentication);
window.addEventListener("focus", probeAuthentication);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") probeAuthentication();
});

updateCharacterCount();
loadConsole().catch((error) => {
  if (error instanceof RequestError && error.status === 401) showLogin();
  else showLogin(error.message || "Operator Gateway에 연결하지 못했습니다.");
});
