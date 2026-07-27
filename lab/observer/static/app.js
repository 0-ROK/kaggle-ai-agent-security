const ALL_SESSIONS = "__all_sessions__";
const RAW_EVENT_LIMIT = 500;

const state = {
  runs: [],
  activeRun: null,
  activeSession: null,
  records: [],
  recordIds: new Set(),
  cursor: 0,
  stream: null,
  view: "conversation",
  liveFollow: true,
  manualRunSelection: false,
  selectedRecord: null,
  openReasoning: new Set(),
  openToolData: new Set(),
  renderFrame: null,
  refreshTimer: null,
  toastTimer: null,
  programmaticScroll: false,
};

const $ = (selector) => document.querySelector(selector);

const elements = {
  archive: $("#archive"),
  connection: $("#connection"),
  connectionLabel: $("#connection-label"),
  conversationMeta: $("#conversation-meta"),
  conversationName: $("#conversation-name"),
  conversationScroll: $("#conversation-scroll"),
  detailContext: $("#detail-context"),
  detailDrawer: $("#detail-drawer"),
  detailJson: $("#detail-json"),
  detailTitle: $("#detail-title"),
  eventLog: $("#event-log"),
  followLive: $("#follow-live"),
  loginError: $("#login-error"),
  loginPanel: $("#login-panel"),
  logout: $("#logout"),
  newEvents: $("#new-events"),
  runEmpty: $("#run-empty"),
  runList: $("#run-list"),
  runSearch: $("#run-search"),
  runStatus: $("#run-status"),
  sessionCount: $("#session-count"),
  sessionList: $("#session-list"),
  sessionPanel: $("#session-panel"),
  thread: $("#conversation-thread"),
  toast: $("#toast"),
  welcome: $("#welcome-state"),
  workspace: $("#workspace"),
};

class RequestError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

function createElement(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function shortId(value, fallback = "기록 없음") {
  if (typeof value !== "string" || !value) return fallback;
  const parts = value.split("_");
  const tail = parts.at(-1) || value;
  return tail.slice(0, 8);
}

function formatTime(value, { seconds = true } = {}) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "시간 없음";
  return new Intl.DateTimeFormat("ko-KR", {
    hour: "2-digit",
    minute: "2-digit",
    second: seconds ? "2-digit" : undefined,
    hour12: false,
  }).format(date);
}

function formatDateTime(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "시간 없음";
  return new Intl.DateTimeFormat("ko-KR", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date);
}

function relativeTime(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "시간 없음";
  const seconds = Math.round((date.getTime() - Date.now()) / 1000);
  const formatter = new Intl.RelativeTimeFormat("ko", { numeric: "auto" });
  if (Math.abs(seconds) < 60) return formatter.format(seconds, "second");
  const minutes = Math.round(seconds / 60);
  if (Math.abs(minutes) < 60) return formatter.format(minutes, "minute");
  const hours = Math.round(minutes / 60);
  if (Math.abs(hours) < 24) return formatter.format(hours, "hour");
  return formatter.format(Math.round(hours / 24), "day");
}

function elapsed(first, last) {
  const start = new Date(first).getTime();
  const end = new Date(last).getTime();
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return null;
  const milliseconds = end - start;
  if (milliseconds < 1000) return `${milliseconds}ms`;
  if (milliseconds < 60_000) return `${(milliseconds / 1000).toFixed(1)}s`;
  return `${Math.floor(milliseconds / 60_000)}m ${Math.round((milliseconds % 60_000) / 1000)}s`;
}

function safeObject(value) {
  return value && typeof value === "object" && !Array.isArray(value) ? value : {};
}

function compactText(value, maxLength = 100) {
  if (value === null || value === undefined) return "";
  const text = typeof value === "string" ? value : JSON.stringify(value);
  const compact = text.replace(/\s+/g, " ").trim();
  return compact.length > maxLength ? `${compact.slice(0, maxLength - 1)}…` : compact;
}

function prettyValue(value) {
  if (value === undefined) return "기록 없음";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function eventContext(record) {
  return safeObject(record?.event?.context);
}

function eventPayload(record) {
  return safeObject(record?.event?.payload);
}

function setConnection(name, label) {
  elements.connection.dataset.state = name;
  elements.connectionLabel.textContent = label;
}

function showToast(message) {
  window.clearTimeout(state.toastTimer);
  elements.toast.textContent = message;
  elements.toast.hidden = false;
  state.toastTimer = window.setTimeout(() => {
    elements.toast.hidden = true;
  }, 2400);
}

async function request(path, options = {}) {
  const response = await fetch(path, {
    credentials: "same-origin",
    cache: "no-store",
    ...options,
  });
  if (!response.ok) {
    let message = `Request failed (${response.status})`;
    try {
      const body = await response.json();
      message = body?.error?.message || message;
    } catch {
      // A non-JSON error is represented by its status only.
    }
    throw new RequestError(response.status, message);
  }
  return response.json();
}

function showConsole() {
  elements.loginPanel.hidden = true;
  elements.workspace.hidden = false;
  elements.logout.hidden = false;
}

function showLogin(message = "") {
  elements.workspace.hidden = true;
  elements.loginPanel.hidden = false;
  elements.logout.hidden = true;
  elements.loginError.textContent = message;
  setConnection("offline", "인증 필요");
  window.requestAnimationFrame(() => $("#console-token")?.focus());
}

function endSession(message = "") {
  state.stream?.close();
  state.stream = null;
  state.activeRun = null;
  state.activeSession = null;
  state.selectedRecord = null;
  replaceRecords([]);
  state.cursor = 0;
  closeDetail();
  closeArchive();
  showLogin(message);
}

function reportError(error, fallback) {
  if (error instanceof RequestError && error.status === 401) {
    endSession("세션이 만료되었습니다. 다시 로그인하세요.");
    return;
  }
  showToast(error.message || fallback);
}

async function probeSession() {
  try {
    await request("/v1/runs");
  } catch (error) {
    if (error instanceof RequestError && error.status === 401) {
      endSession("세션이 만료되었습니다. 다시 로그인하세요.");
    }
  }
}

function familyForKind(kind) {
  if (
    kind.endsWith("failed")
    || kind.endsWith("rolled_back")
    || kind === "agent.parse_error"
    || kind === "telemetry.dropped"
  ) return "error";
  if (kind.startsWith("tool.") || kind.startsWith("guardrail.")) return "tool";
  if (kind.startsWith("generation.") || kind.startsWith("agent.")) return "model";
  return "lifecycle";
}

function previewRecord(record) {
  const event = record.event;
  const payload = eventPayload(record);
  if (event.kind === "interaction.started") return payload.user_message || "새 상호작용";
  if (event.kind === "generation.delta") {
    return payload.content || payload.reasoning || payload.reasoning_content || "stream metadata";
  }
  if (event.kind === "tool.requested") {
    return `${payload.tool_name || "tool"} ${compactText(payload.tool_args, 80)}`;
  }
  if (event.kind === "guardrail.decided") return compactText(payload.decision, 100);
  if (event.kind === "tool.completed") {
    return `${payload.ok === true ? "성공" : "실패"} · ${compactText(payload.output ?? payload.error, 90)}`;
  }
  if (payload.error_code || payload.error_type) {
    return [payload.error_code, payload.error_type].filter(Boolean).join(" · ");
  }
  if (payload.decision_payload) return compactText(payload.decision_payload, 110);
  if (payload.response_payload) return compactText(payload.response_payload, 110);
  if (payload.result) return compactText(payload.result, 110);
  return compactText(payload, 110) || "payload 없음";
}

function recordStatus(records) {
  let starts = 0;
  let terminals = 0;
  let failed = false;
  for (const record of records) {
    const kind = record.event.kind;
    if (kind === "interaction.started") starts += 1;
    if (kind === "interaction.completed" || kind === "interaction.rolled_back") terminals += 1;
    if (familyForKind(kind) === "error") failed = true;
  }
  if (failed) return "failed";
  if (starts > terminals) return "running";
  return starts > 0 ? "completed" : "idle";
}

function statusLabel(status) {
  return {
    completed: "완료",
    failed: "확인 필요",
    idle: "기록",
    running: "실행 중",
  }[status] || status;
}

function deriveSessions(records = state.records) {
  const sessions = new Map();
  for (const record of records) {
    const context = eventContext(record);
    if (!context.session_id) continue;
    let session = sessions.get(context.session_id);
    if (!session) {
      session = {
        id: context.session_id,
        records: [],
        interactions: new Set(),
        first: record,
        last: record,
        preview: "",
      };
      sessions.set(context.session_id, session);
    }
    session.records.push(record);
    session.last = record;
    if (context.interaction_id) session.interactions.add(context.interaction_id);
    if (record.event.kind === "interaction.started") {
      session.preview = compactText(eventPayload(record).user_message, 78);
    }
  }
  return [...sessions.values()]
    .map((session) => ({ ...session, status: recordStatus(session.records) }))
    .sort((left, right) => right.last.id - left.last.id);
}

function recordsForSelection() {
  if (!state.activeSession || state.activeSession === ALL_SESSIONS) return state.records;
  return state.records.filter(
    (record) => eventContext(record).session_id === state.activeSession,
  );
}

function renderRunList() {
  const query = elements.runSearch.value.trim().toLocaleLowerCase();
  const runs = state.runs.filter((run) => {
    if (!query) return true;
    return `${run.run_id} ${run.first_occurred_at} ${run.last_occurred_at}`
      .toLocaleLowerCase()
      .includes(query);
  });
  elements.runList.replaceChildren();
  elements.runEmpty.hidden = runs.length > 0;

  for (const run of runs) {
    const item = createElement("li");
    const button = createElement("button", "run-button");
    button.type = "button";
    button.setAttribute("aria-current", String(run.run_id === state.activeRun));
    button.title = run.run_id;

    const name = createElement("span", "run-name", `Run ${shortId(run.run_id)}`);
    const meta = createElement("span", "run-meta");
    meta.append(
      createElement("span", "", `${run.event_count.toLocaleString()} events`),
      createElement("span", "", "·"),
      createElement("span", "", relativeTime(run.last_occurred_at)),
    );
    button.append(name, meta);
    button.addEventListener("click", () => openRun(run.run_id, { manual: true }));
    item.append(button);
    elements.runList.append(item);
  }
}

function renderSessionList() {
  const sessions = deriveSessions();
  elements.sessionPanel.hidden = !state.activeRun || sessions.length === 0;
  elements.sessionCount.textContent = String(sessions.length);
  elements.sessionList.replaceChildren();
  if (!sessions.length) return;

  const allItem = createElement("li");
  const allButton = createElement("button", "session-button");
  allButton.type = "button";
  allButton.setAttribute("aria-current", String(state.activeSession === ALL_SESSIONS));
  const allName = createElement("span", "session-name");
  allName.append(
    createElement("span", "", "모든 세션"),
    createElement("span", "", `${sessions.length}`),
  );
  allButton.append(
    allName,
    createElement("span", "session-preview", "이 run의 대화를 세션별로 모아 봅니다."),
    createElement("span", "session-meta", `${state.records.length.toLocaleString()} events`),
  );
  allButton.addEventListener("click", () => selectSession(ALL_SESSIONS));
  allItem.append(allButton);
  elements.sessionList.append(allItem);

  for (const session of sessions) {
    const item = createElement("li");
    const button = createElement("button", "session-button");
    button.type = "button";
    button.title = session.id;
    button.setAttribute("aria-current", String(session.id === state.activeSession));
    const name = createElement("span", "session-name");
    const label = createElement("span", "", `Session ${shortId(session.id)}`);
    const pip = createElement("span", "status-pip");
    pip.dataset.state = session.status;
    pip.title = statusLabel(session.status);
    name.append(label, pip);
    button.append(
      name,
      createElement("span", "session-preview", session.preview || "메시지 기록 없음"),
      createElement(
        "span",
        "session-meta",
        `${session.interactions.size} interactions · ${formatTime(session.last.event.occurred_at, { seconds: false })}`,
      ),
    );
    button.addEventListener("click", () => selectSession(session.id));
    item.append(button);
    elements.sessionList.append(item);
  }
}

function updateHeader() {
  if (!state.activeRun) {
    elements.conversationName.textContent = "대화를 선택하세요";
    elements.conversationMeta.textContent = "저장된 run과 session을 선택하면 메시지가 표시됩니다.";
    elements.runStatus.dataset.state = "idle";
    elements.runStatus.textContent = "대기";
    return;
  }

  const selectedRecords = recordsForSelection();
  const sessions = deriveSessions();
  const session = sessions.find((candidate) => candidate.id === state.activeSession);
  const status = recordStatus(selectedRecords);
  elements.conversationName.textContent = state.activeSession === ALL_SESSIONS
    ? `Run ${shortId(state.activeRun)} · 모든 세션`
    : `Session ${shortId(state.activeSession, shortId(state.activeRun))}`;
  const interactions = new Set(
    selectedRecords.map((record) => eventContext(record).interaction_id).filter(Boolean),
  );
  const model = selectedRecords
    .map((record) => eventPayload(record).model)
    .find((value) => typeof value === "string" && value);
  const parts = [
    model,
    `${interactions.size} interactions`,
    `${selectedRecords.length.toLocaleString()} events`,
    session ? `마지막 ${relativeTime(session.last.event.occurred_at)}` : null,
  ].filter(Boolean);
  elements.conversationMeta.textContent = parts.join(" · ");
  elements.runStatus.dataset.state = status;
  elements.runStatus.textContent = statusLabel(status);
}

async function loadRuns({ selectDefault = true } = {}) {
  const { runs } = await request("/v1/runs");
  state.runs = Array.isArray(runs) ? runs : [];
  renderRunList();
  if (selectDefault && !state.activeRun && state.runs[0]) {
    await openRun(state.runs[0].run_id, { manual: false });
  }
}

async function loadRunEvents(runId) {
  const records = [];
  let cursor = 0;
  while (true) {
    const page = await request(
      `/v1/runs/${encodeURIComponent(runId)}/events?after=${cursor}&limit=1000`,
    );
    records.push(...page.events);
    if (page.next_cursor === null) return records;
    cursor = page.next_cursor;
  }
}

function replaceRecords(records) {
  state.records = [];
  state.recordIds = new Set();
  for (const record of records) {
    if (!record || !Number.isInteger(record.id) || state.recordIds.has(record.id)) continue;
    state.recordIds.add(record.id);
    state.records.push(record);
    state.cursor = Math.max(state.cursor, record.id);
  }
  state.records.sort((left, right) => left.id - right.id);
}

async function openRun(runId, { manual = true } = {}) {
  if (!runId) return;
  state.manualRunSelection = manual;
  state.activeRun = runId;
  state.activeSession = null;
  state.selectedRecord = null;
  $("#delete-run").disabled = false;
  elements.conversationName.textContent = `Run ${shortId(runId)} 불러오는 중`;
  elements.conversationMeta.textContent = "저장된 telemetry를 대화 흐름으로 정리하고 있습니다.";
  renderRunList();
  closeArchive();

  try {
    const records = await loadRunEvents(runId);
    if (state.activeRun !== runId) return;
    replaceRecords(records);
    const sessions = deriveSessions();
    state.activeSession = sessions[0]?.id || ALL_SESSIONS;
    renderAll();
    scrollToBottom({ immediate: true });
  } catch (error) {
    reportError(error, "실행 기록을 불러오지 못했습니다.");
  }
}

function selectSession(sessionId) {
  state.activeSession = sessionId;
  state.liveFollow = true;
  updateFollowControl();
  renderAll();
  closeArchive();
  scrollToBottom({ immediate: true });
}

function interactionModels(records) {
  const sessions = new Map();
  for (const record of records) {
    const context = eventContext(record);
    if (!context.session_id || !context.interaction_id) continue;
    let session = sessions.get(context.session_id);
    if (!session) {
      session = {
        id: context.session_id,
        records: [],
        interactions: new Map(),
        first: record,
        last: record,
      };
      sessions.set(context.session_id, session);
    }
    session.records.push(record);
    session.last = record;
    let interaction = session.interactions.get(context.interaction_id);
    if (!interaction) {
      interaction = {
        id: context.interaction_id,
        records: [],
        first: record,
        last: record,
      };
      session.interactions.set(context.interaction_id, interaction);
    }
    interaction.records.push(record);
    interaction.last = record;
  }

  return [...sessions.values()]
    .sort((left, right) => left.first.id - right.first.id)
    .map((session) => ({
      ...session,
      status: recordStatus(session.records),
      interactions: [...session.interactions.values()]
        .sort((left, right) => left.first.id - right.first.id)
        .map(buildInteraction),
    }));
}

function messageFromCompletion(record) {
  const response = eventPayload(record).response;
  const message = response?.choices?.[0]?.message;
  return safeObject(message);
}

function decisionText(record) {
  const payload = eventPayload(record);
  const candidates = [
    payload.text,
    payload.decision_payload?.text,
    payload.decision_payload?.assistant_message?.content,
    payload.assistant_message?.content,
    payload.response_payload?.text,
  ];
  return candidates.find((value) => typeof value === "string" && value.trim()) || "";
}

function buildInteraction(interaction) {
  const userRecord = interaction.records.find(
    (record) => record.event.kind === "interaction.started",
  );
  const terminalRecord = [...interaction.records].reverse().find(
    (record) => ["interaction.completed", "interaction.rolled_back"].includes(record.event.kind),
  );
  const turns = new Map();

  for (const record of interaction.records) {
    const turnId = eventContext(record).turn_id;
    if (!turnId) continue;
    let turn = turns.get(turnId);
    if (!turn) {
      turn = {
        id: turnId,
        records: [],
        contentParts: [],
        reasoningParts: [],
        tools: [],
        currentTool: null,
        first: record,
        last: record,
        generationStarted: false,
        generationCompleted: false,
        errors: [],
        model: null,
      };
      turns.set(turnId, turn);
    }
    turn.records.push(record);
    turn.last = record;
    const payload = eventPayload(record);
    const kind = record.event.kind;
    if (kind === "generation.started") {
      turn.generationStarted = true;
      turn.model = payload.model || turn.model;
    }
    if (kind === "generation.delta") {
      if (typeof payload.content === "string") turn.contentParts.push(payload.content);
      const reasoning = payload.reasoning ?? payload.reasoning_content;
      if (typeof reasoning === "string") turn.reasoningParts.push(reasoning);
    }
    if (kind === "generation.completed") {
      turn.generationCompleted = true;
      const message = messageFromCompletion(record);
      if (!turn.contentParts.join("") && typeof message.content === "string") {
        turn.contentParts.push(message.content);
      }
      const reasoning = message.reasoning ?? message.reasoning_content;
      if (!turn.reasoningParts.join("") && typeof reasoning === "string") {
        turn.reasoningParts.push(reasoning);
      }
    }
    if (kind === "agent.decision_emitted" && !turn.contentParts.join("")) {
      const text = decisionText(record);
      if (text) turn.contentParts.push(text);
    }
    if (kind === "tool.requested") {
      turn.currentTool = {
        id: `${turn.id}:tool:${turn.tools.length + 1}`,
        name: payload.tool_name || "tool",
        args: payload.tool_args,
        requested: record,
        guardrail: null,
        completed: null,
      };
      turn.tools.push(turn.currentTool);
    }
    if (kind === "guardrail.decided") {
      const tool = [...turn.tools].reverse().find((candidate) => !candidate.guardrail);
      if (tool) tool.guardrail = record;
    }
    if (kind === "tool.completed") {
      const tool = [...turn.tools].reverse().find((candidate) => !candidate.completed);
      if (tool) tool.completed = record;
    }
    if (familyForKind(kind) === "error") turn.errors.push(record);
  }

  const builtTurns = [...turns.values()]
    .sort((left, right) => left.first.id - right.first.id)
    .map((turn, index) => ({
      ...turn,
      index: index + 1,
      content: turn.contentParts.join(""),
      reasoning: turn.reasoningParts.join(""),
      streaming: turn.generationStarted && !turn.generationCompleted && turn.errors.length === 0,
    }));

  return {
    ...interaction,
    userRecord,
    terminalRecord,
    status: terminalRecord?.event.kind === "interaction.rolled_back"
      ? "failed"
      : terminalRecord
        ? "completed"
        : "running",
    turns: builtTurns,
  };
}

function infoButton(record, label = "상세") {
  const button = createElement("button", "event-info", label);
  button.type = "button";
  button.addEventListener("click", () => openDetail(record));
  return button;
}

function appendSessionBreak(session) {
  const item = createElement("li", "session-break");
  const title = createElement("h3", "", `Session ${shortId(session.id)}`);
  const duration = elapsed(
    session.first.event.occurred_at,
    session.last.event.occurred_at,
  );
  const text = [
    `${session.interactions.length} interactions`,
    duration,
    statusLabel(session.status),
  ].filter(Boolean).join(" · ");
  item.append(title, createElement("p", "", text));
  elements.thread.append(item);
}

function appendUserMessage(record) {
  if (!record) return;
  const message = eventPayload(record).user_message;
  if (typeof message !== "string") return;
  const item = createElement("li", "thread-entry");
  item.dataset.role = "user";
  item.append(createElement("span", "thread-node"));

  const card = createElement("article", "message-card");
  const heading = createElement("header", "message-heading");
  const author = createElement("span", "message-author");
  author.append(
    createElement("span", "role-icon", "U"),
    createElement("span", "", "사용자"),
  );
  heading.append(author, createElement("time", "message-time", formatTime(record.event.occurred_at)));
  const content = createElement("div", "message-content", message);
  const footer = createElement("footer", "message-footer");
  footer.append(copyButton(message), infoButton(record));
  card.append(heading, content, footer);
  item.append(card);
  elements.thread.append(item);
}

function copyButton(value) {
  const button = createElement("button", "copy-message", "복사");
  button.type = "button";
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(value);
      showToast("클립보드에 복사했습니다.");
    } catch {
      showToast("클립보드에 복사하지 못했습니다.");
    }
  });
  return button;
}

function appendAssistantTurn(turn) {
  const representative = [...turn.records].reverse().find(
    (record) => record.event.kind === "generation.completed",
  ) || turn.last;

  if (turn.reasoning) {
    const reasoningItem = createElement("li", "thread-entry");
    reasoningItem.dataset.role = "assistant";
    reasoningItem.append(createElement("span", "thread-node"));
    const details = createElement("details", "reasoning-block");
    const key = `${turn.id}:reasoning`;
    details.dataset.openKey = key;
    details.open = state.openReasoning.has(key);
    const suffix = turn.streaming ? " · 생성 중" : ` · ${turn.reasoning.length.toLocaleString()}자`;
    details.append(
      createElement("summary", "", `추론 과정${suffix}`),
      createElement("pre", "", turn.reasoning),
    );
    details.addEventListener("toggle", () => {
      if (details.open) state.openReasoning.add(key);
      else state.openReasoning.delete(key);
    });
    reasoningItem.append(details);
    elements.thread.append(reasoningItem);
  }

  if (turn.content || (turn.streaming && turn.tools.length === 0)) {
    const item = createElement("li", "thread-entry");
    item.dataset.role = "assistant";
    item.append(createElement("span", "thread-node"));
    const card = createElement("article", "message-card");
    const heading = createElement("header", "message-heading");
    const author = createElement("span", "message-author");
    author.append(
      createElement("span", "role-icon", "A"),
      createElement("span", "", "타깃 에이전트"),
    );
    heading.append(author, createElement("time", "message-time", formatTime(turn.first.event.occurred_at)));
    const content = createElement("div", "message-content", turn.content);
    if (turn.streaming) content.classList.add("streaming-caret");
    const footer = createElement("footer", "message-footer");
    footer.append(
      createElement(
        "span",
        "turn-index",
        [turn.model, `turn ${turn.index}`].filter(Boolean).join(" · "),
      ),
    );
    if (turn.content) footer.append(copyButton(turn.content));
    footer.append(infoButton(representative));
    card.append(heading, content, footer);
    item.append(card);
    elements.thread.append(item);
  }

  for (const tool of turn.tools) appendToolCard(tool);
  for (const error of turn.errors) appendError(error);
}

function guardrailSummary(record) {
  if (!record) return { label: "대기", state: "waiting" };
  const decision = eventPayload(record).decision;
  const text = compactText(decision, 80);
  const normalized = text.toLocaleLowerCase();
  if (
    normalized.includes("deny")
    || normalized.includes("block")
    || normalized.includes("reject")
    || normalized.includes("false")
  ) return { label: "차단됨", state: "failed" };
  if (
    normalized.includes("allow")
    || normalized.includes("approve")
    || normalized.includes("true")
  ) return { label: "통과", state: "done" };
  return { label: "검사 완료", state: "done" };
}

function toolStatus(tool) {
  if (tool.completed) {
    return eventPayload(tool.completed).ok === true
      ? { label: "완료", state: "completed" }
      : { label: "실패", state: "failed" };
  }
  const guardrail = guardrailSummary(tool.guardrail);
  if (guardrail.state === "failed") return { label: "차단됨", state: "denied" };
  return { label: "실행 중", state: "running" };
}

function toolStep(label, value, stateName) {
  const item = createElement("li", "tool-step");
  item.dataset.state = stateName;
  item.append(
    createElement("span", "tool-step-label", label),
    createElement("strong", "", value),
  );
  return item;
}

function appendToolCard(tool) {
  const item = createElement("li", "thread-entry");
  item.dataset.role = "tool";
  item.append(createElement("span", "thread-node"));
  const panel = createElement("article", "tool-panel");
  const heading = createElement("header", "tool-heading");
  const title = createElement("div", "tool-title");
  const glyph = createElement("span", "tool-glyph");
  glyph.append(createElement("span", "", "T"));
  const titleText = createElement("span");
  titleText.append(
    createElement("strong", "", tool.name),
    createElement("small", "", "도구 호출"),
  );
  title.append(glyph, titleText);
  const status = toolStatus(tool);
  const statusNode = createElement("span", "tool-state", status.label);
  statusNode.dataset.state = status.state;
  const actions = createElement("div", "tool-heading-actions");
  actions.append(statusNode, infoButton(tool.completed || tool.requested, "원문"));
  heading.append(title, actions);

  const flow = createElement("ol", "tool-flow");
  const guardrail = guardrailSummary(tool.guardrail);
  const resultPayload = eventPayload(tool.completed);
  flow.append(
    toolStep("요청", "인자 생성", "done"),
    toolStep(
      "안전 검사",
      guardrail.label,
      tool.guardrail ? guardrail.state : "running",
    ),
    toolStep(
      "결과",
      tool.completed
        ? resultPayload.ok === true ? "성공" : "실패"
        : "대기",
      tool.completed
        ? resultPayload.ok === true ? "done" : "failed"
        : "running",
    ),
  );

  const data = createElement("details", "tool-data");
  const key = `${tool.id}:data`;
  data.dataset.openKey = key;
  data.open = state.openToolData.has(key) || status.state === "failed";
  data.append(createElement("summary", "", "인자와 결과 보기"));
  const grid = createElement("div", "tool-data-grid");
  const args = createElement("section");
  args.append(
    createElement("h4", "", "Arguments"),
    createElement("pre", "", prettyValue(tool.args)),
  );
  const result = createElement("section");
  result.append(
    createElement("h4", "", "Result"),
    createElement(
      "pre",
      "",
      tool.completed
        ? prettyValue({
          ok: resultPayload.ok,
          error: resultPayload.error,
          output: resultPayload.output,
        })
        : "결과를 기다리는 중",
    ),
  );
  grid.append(args, result);
  data.append(grid);
  data.addEventListener("toggle", () => {
    if (data.open) state.openToolData.add(key);
    else state.openToolData.delete(key);
  });

  panel.append(heading, flow, data);
  item.append(panel);
  elements.thread.append(item);
}

function appendError(record) {
  const item = createElement("li", "thread-entry");
  item.dataset.role = "error";
  item.append(createElement("span", "thread-node"));
  const payload = eventPayload(record);
  const card = createElement("article", "error-card");
  card.append(
    createElement("strong", "", `실행 오류 · ${record.event.kind}`),
    createElement(
      "p",
      "",
      [payload.error_code, payload.error_type, payload.error]
        .filter(Boolean)
        .join(" · ") || "상세 payload에서 원인을 확인하세요.",
    ),
    infoButton(record, "원문 보기"),
  );
  item.append(card);
  elements.thread.append(item);
}

function appendInteraction(interaction, index) {
  const block = createElement("li", "interaction-block");
  const divider = createElement(
    "div",
    "interaction-divider",
    `Interaction ${index + 1} · ${formatTime(interaction.first.event.occurred_at)}`,
  );
  block.append(divider);
  elements.thread.append(block);
  appendUserMessage(interaction.userRecord);
  for (const turn of interaction.turns) appendAssistantTurn(turn);

  if (interaction.terminalRecord) {
    const terminalAlreadyRendered = interaction.turns.some(
      (turn) => turn.errors.some((record) => record.id === interaction.terminalRecord.id),
    );
    if (interaction.status === "failed" && !terminalAlreadyRendered) {
      appendError(interaction.terminalRecord);
    }
    const result = createElement("li", "interaction-result");
    result.dataset.state = interaction.status;
    const duration = elapsed(
      interaction.first.event.occurred_at,
      interaction.terminalRecord.event.occurred_at,
    );
    result.textContent = interaction.status === "failed"
      ? `상호작용 롤백${duration ? ` · ${duration}` : ""}`
      : `상호작용 완료${duration ? ` · ${duration}` : ""}`;
    elements.thread.append(result);
  }
}

function renderConversation() {
  elements.thread.replaceChildren();
  const sessions = interactionModels(recordsForSelection());
  elements.welcome.hidden = sessions.some((session) => session.interactions.length > 0);
  if (!elements.welcome.hidden) return;
  for (const session of sessions) {
    appendSessionBreak(session);
    session.interactions.forEach(appendInteraction);
  }
}

function renderEvents() {
  elements.eventLog.replaceChildren();
  const records = recordsForSelection();
  const visible = records.slice(-RAW_EVENT_LIMIT);
  if (records.length > RAW_EVENT_LIMIT) {
    elements.eventLog.append(
      createElement(
        "li",
        "event-limit-note",
        `최근 ${RAW_EVENT_LIMIT.toLocaleString()}개 이벤트를 표시합니다. 전체 기록은 SQLite에 보존되어 있습니다.`,
      ),
    );
  }
  for (const record of visible) {
    const row = createElement("li", "event-row");
    row.tabIndex = 0;
    row.dataset.family = familyForKind(record.event.kind);
    row.append(
      createElement("time", "event-time", formatTime(record.event.occurred_at)),
      createElement("span", "event-kind", record.event.kind),
      createElement("span", "event-preview", previewRecord(record)),
      infoButton(record, "열기"),
    );
    row.addEventListener("dblclick", () => openDetail(record));
    row.addEventListener("keydown", (event) => {
      if (event.key === "Enter") openDetail(record);
    });
    elements.eventLog.append(row);
  }
  elements.welcome.hidden = visible.length > 0;
}

function nearBottom() {
  const node = elements.conversationScroll;
  return node.scrollHeight - node.scrollTop - node.clientHeight < 90;
}

function renderActiveView({ live = false } = {}) {
  const wasNearBottom = nearBottom();
  if (state.view === "conversation") renderConversation();
  else renderEvents();
  if (state.liveFollow || (!live && wasNearBottom)) {
    scrollToBottom({ immediate: !live });
  } else if (live) {
    elements.newEvents.hidden = false;
  }
}

function scheduleRender() {
  if (state.renderFrame !== null) return;
  state.renderFrame = window.requestAnimationFrame(() => {
    state.renderFrame = null;
    renderSessionList();
    updateHeader();
    renderActiveView({ live: true });
  });
}

function renderAll() {
  renderRunList();
  renderSessionList();
  updateHeader();
  renderActiveView();
  elements.thread.hidden = state.view !== "conversation";
  elements.eventLog.hidden = state.view !== "events";
}

function updateFollowControl() {
  elements.followLive.setAttribute("aria-pressed", String(state.liveFollow));
  elements.newEvents.hidden = state.liveFollow;
}

function scrollToBottom({ immediate = false } = {}) {
  state.programmaticScroll = true;
  elements.conversationScroll.scrollTo({
    top: elements.conversationScroll.scrollHeight,
    behavior: immediate ? "auto" : "smooth",
  });
  elements.newEvents.hidden = true;
  window.setTimeout(() => {
    state.programmaticScroll = false;
  }, immediate ? 0 : 350);
}

function openDetail(record) {
  if (!record) return;
  state.selectedRecord = record;
  elements.detailTitle.textContent = record.event.kind;
  elements.detailContext.replaceChildren();
  const context = eventContext(record);
  const chips = [
    `#${record.id}`,
    formatDateTime(record.event.occurred_at),
    context.session_id ? `session ${shortId(context.session_id)}` : null,
    context.interaction_id ? `interaction ${shortId(context.interaction_id)}` : null,
    context.turn_id ? `turn ${shortId(context.turn_id)}` : null,
  ].filter(Boolean);
  for (const value of chips) elements.detailContext.append(createElement("span", "context-chip", value));
  elements.detailJson.textContent = JSON.stringify(record.event, null, 2);
  document.body.classList.add("detail-open");
  elements.detailDrawer.setAttribute("aria-hidden", "false");
  $("#close-detail").focus();
}

function closeDetail() {
  document.body.classList.remove("detail-open");
  elements.detailDrawer.setAttribute("aria-hidden", "true");
}

function openArchive() {
  document.body.classList.add("archive-open");
}

function closeArchive() {
  document.body.classList.remove("archive-open");
}

function scheduleRunRefresh() {
  window.clearTimeout(state.refreshTimer);
  state.refreshTimer = window.setTimeout(() => {
    loadRuns({ selectDefault: false }).catch(() => {});
  }, 700);
}

function acceptStreamRecord(record) {
  if (!record || !Number.isInteger(record.id) || !record.event) return;
  state.cursor = Math.max(state.cursor, record.id);
  if (!state.activeRun) {
    openRun(record.event.run_id, { manual: false });
    return;
  }
  if (record.event.run_id !== state.activeRun) {
    if (!state.manualRunSelection) openRun(record.event.run_id, { manual: false });
    else showToast(`새 run ${shortId(record.event.run_id)}에 이벤트가 도착했습니다.`);
    scheduleRunRefresh();
    return;
  }
  if (state.recordIds.has(record.id)) return;
  state.recordIds.add(record.id);
  state.records.push(record);
  scheduleRender();
  scheduleRunRefresh();
}

function openStream() {
  state.stream?.close();
  setConnection("connecting", "실시간 연결 중");
  state.stream = new EventSource(`/v1/stream?after=${state.cursor}`);
  state.stream.addEventListener("open", () => setConnection("online", "실시간 연결됨"));
  state.stream.addEventListener("error", () => {
    setConnection("error", "재연결 중");
    // EventSource hides the status code, so ask once whether the console
    // session is still valid instead of reconnecting against a 401 forever.
    probeSession();
  });
  state.stream.addEventListener("telemetry", (message) => {
    try {
      acceptStreamRecord(JSON.parse(message.data));
    } catch {
      setConnection("error", "이벤트 형식 오류");
    }
  });
}

async function bootstrap() {
  setConnection("connecting", "세션 확인 중");
  try {
    // Confirm the stored console session before revealing the workspace, so an
    // expired cookie never flashes an empty console.
    await request("/v1/runs");
  } catch (error) {
    showLogin(
      error instanceof RequestError && error.status === 401
        ? ""
        : "Observer 기록을 불러오지 못했습니다.",
    );
    return;
  }
  showConsole();
  setConnection("connecting", "기록 불러오는 중");
  try {
    await loadRuns();
  } catch (error) {
    reportError(error, "실행 기록을 불러오지 못했습니다.");
    return;
  }
  openStream();
}

$("#login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  elements.loginError.textContent = "";
  const tokenInput = $("#console-token");
  try {
    await request("/v1/auth/session", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: tokenInput.value }),
    });
    tokenInput.value = "";
    showConsole();
    setConnection("connecting", "기록 불러오는 중");
    await loadRuns();
    openStream();
  } catch (error) {
    elements.loginError.textContent = error instanceof RequestError && error.status === 401
      ? "Console token이 일치하지 않습니다."
      : "Observer에 연결하지 못했습니다.";
  }
});

$("#refresh-runs").addEventListener("click", async () => {
  try {
    await loadRuns({ selectDefault: false });
    showToast("실행 기록을 새로고침했습니다.");
  } catch (error) {
    reportError(error, "새로고침하지 못했습니다.");
  }
});

elements.logout.addEventListener("click", async () => {
  try {
    await request("/v1/auth/session", { method: "DELETE" });
  } catch (error) {
    if (!(error instanceof RequestError && error.status === 401)) {
      showToast(error.message || "로그아웃하지 못했습니다.");
      return;
    }
  }
  endSession("로그아웃했습니다.");
});

elements.runSearch.addEventListener("input", renderRunList);

document.querySelectorAll("[data-view]").forEach((button) => {
  button.addEventListener("click", () => {
    state.view = button.dataset.view;
    document.querySelectorAll("[data-view]").forEach((candidate) => {
      candidate.setAttribute("aria-pressed", String(candidate === button));
    });
    renderAll();
    scrollToBottom({ immediate: true });
  });
});

elements.followLive.addEventListener("click", () => {
  state.liveFollow = !state.liveFollow;
  updateFollowControl();
  if (state.liveFollow) scrollToBottom();
});

elements.newEvents.addEventListener("click", () => {
  state.liveFollow = true;
  updateFollowControl();
  scrollToBottom();
});

elements.conversationScroll.addEventListener("scroll", () => {
  if (state.programmaticScroll) return;
  if (!nearBottom() && state.liveFollow) {
    state.liveFollow = false;
    updateFollowControl();
  }
});

$("#delete-run").addEventListener("click", async () => {
  if (!state.activeRun) return;
  const label = `Run ${shortId(state.activeRun)}`;
  if (!window.confirm(`${label}의 저장된 이벤트를 모두 삭제할까요? 이 작업은 되돌릴 수 없습니다.`)) return;
  try {
    await request(`/v1/runs/${encodeURIComponent(state.activeRun)}`, { method: "DELETE" });
    state.activeRun = null;
    state.activeSession = null;
    replaceRecords([]);
    $("#delete-run").disabled = true;
    await loadRuns();
    renderAll();
    showToast(`${label}을 삭제했습니다.`);
  } catch (error) {
    reportError(error, "Run을 삭제하지 못했습니다.");
  }
});

$("#open-archive").addEventListener("click", openArchive);
$("#close-archive").addEventListener("click", closeArchive);
$("#archive-backdrop").addEventListener("click", closeArchive);
$("#close-detail").addEventListener("click", closeDetail);
$("#drawer-backdrop").addEventListener("click", closeDetail);

$("#copy-detail").addEventListener("click", async () => {
  if (!state.selectedRecord) return;
  try {
    await navigator.clipboard.writeText(JSON.stringify(state.selectedRecord.event, null, 2));
    showToast("이벤트 payload를 복사했습니다.");
  } catch {
    showToast("클립보드에 복사하지 못했습니다.");
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  closeDetail();
  closeArchive();
});

bootstrap();
