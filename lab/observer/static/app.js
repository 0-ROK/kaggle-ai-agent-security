const state = {
  activeRun: null,
  cursor: 0,
  eventCount: 0,
  stream: null,
  assistantCards: new Map(),
  toolCards: new Map(),
};

const $ = (selector) => document.querySelector(selector);
const connection = $("#connection");
const timeline = $("#timeline");
const runList = $("#run-list");
const detail = $("#detail");
const detailEmpty = $("#detail-empty");

function setConnection(stateName, label) {
  connection.dataset.state = stateName;
  connection.textContent = label;
}

async function request(path, options = {}) {
  const response = await fetch(path, { credentials: "same-origin", ...options });
  if (!response.ok) throw new Error(`Request failed (${response.status})`);
  return response.json();
}

function formatTime(value) {
  try { return new Date(value).toLocaleTimeString(); } catch { return value; }
}

function preview(event) {
  const payload = event.payload || {};
  if (event.kind === "generation.delta") return payload.content || payload.reasoning || "…";
  if (payload.decision_payload) return JSON.stringify(payload.decision_payload);
  if (payload.response_payload) return JSON.stringify(payload.response_payload);
  if (payload.output) return typeof payload.output === "string" ? payload.output : JSON.stringify(payload.output);
  if (payload.user_message) return payload.user_message;
  return JSON.stringify(payload);
}

function selectEvent(record) {
  detail.hidden = false;
  detailEmpty.hidden = true;
  detail.textContent = JSON.stringify(record.event, null, 2);
}

function eventKey(event, suffix = "") {
  const context = event.context || {};
  return [event.run_id, context.session_id || "sessionless", context.interaction_id || "outside", context.turn_id || "turnless", suffix].join(":");
}

function noteEvent(record) {
  state.cursor = Math.max(state.cursor, record.id);
  if (state.activeRun && record.event.run_id !== state.activeRun) return false;
  state.eventCount += 1;
  $("#event-count").textContent = `${state.eventCount} events`;
  return true;
}

function makeCard(record, className) {
  const item = document.createElement("li");
  item.className = `event ${className}`;
  item.dataset.kind = record.event.kind;
  item.tabIndex = 0;
  item.addEventListener("click", () => selectEvent(record));
  item.addEventListener("keydown", (input) => { if (input.key === "Enter") selectEvent(record); });
  timeline.append(item);
  return item;
}

function appendRawEvent(record, { streaming = false } = {}) {
  const event = record.event;
  const item = makeCard(record, "raw-event");
  item.innerHTML = '<div class="event-head"><span class="event-kind"></span><time></time></div><div class="event-preview"></div>';
  item.querySelector(".event-kind").textContent = event.kind;
  item.querySelector("time").textContent = formatTime(event.occurred_at);
  const body = item.querySelector(".event-preview");
  body.textContent = preview(event);
  if (event.payload?.reasoning || event.kind.includes("reasoning")) body.classList.add("reasoning");
  if (streaming && event.kind === "generation.delta") body.classList.add("streaming");
  return item;
}

function assistantCard(record) {
  const key = eventKey(record.event, "assistant");
  const existing = state.assistantCards.get(key);
  if (existing) return existing;
  const item = makeCard(record, "assistant-card");
  item.innerHTML = '<div class="event-head"><span class="event-kind">assistant stream</span><time></time></div><div class="assistant-text"></div><details class="reasoning-card"><summary>reasoning · hidden</summary><pre></pre></details>';
  item.querySelector("time").textContent = formatTime(record.event.occurred_at);
  const card = {
    item,
    text: item.querySelector(".assistant-text"),
    reasoning: item.querySelector(".reasoning-card"),
    reasoningText: item.querySelector(".reasoning-card pre"),
  };
  state.assistantCards.set(key, card);
  return card;
}

function appendGenerationDelta(record, streaming) {
  const payload = record.event.payload || {};
  const hasText = typeof payload.content === "string" && payload.content.length > 0;
  const reasoning = payload.reasoning ?? payload.reasoning_content;
  const hasReasoning = typeof reasoning === "string" && reasoning.length > 0;
  if (!hasText && !hasReasoning) {
    appendRawEvent(record, { streaming });
    return;
  }
  const card = assistantCard(record);
  if (hasText) card.text.textContent += payload.content;
  if (hasReasoning) card.reasoningText.textContent += reasoning;
  if (streaming) card.item.classList.add("streaming");
}

function toolCard(record) {
  const payload = record.event.payload || {};
  const name = typeof payload.tool_name === "string" ? payload.tool_name : "tool";
  const key = eventKey(record.event, `tool:${name}`);
  const existing = state.toolCards.get(key);
  if (existing) return existing;
  const item = makeCard(record, "tool-card-wrap");
  const card = document.createElement("details");
  card.className = "tool-card";
  card.open = true;
  card.innerHTML = '<summary><span class="tool-name"></span><span class="tool-state">created</span></summary><ol class="tool-stages"></ol>';
  card.querySelector(".tool-name").textContent = name;
  item.append(card);
  const result = { item, card, state: card.querySelector(".tool-state"), stages: card.querySelector(".tool-stages") };
  state.toolCards.set(key, result);
  return result;
}

function appendToolEvent(record) {
  const event = record.event;
  const payload = event.payload || {};
  const card = toolCard(record);
  const stage = document.createElement("li");
  stage.className = "tool-stage";
  const labels = {
    "tool.requested": "created",
    "guardrail.decided": "guardrail",
    "tool.completed": "result",
  };
  const label = labels[event.kind] || event.kind;
  let value = payload;
  if (event.kind === "tool.requested") value = payload.tool_args;
  if (event.kind === "guardrail.decided") value = payload.decision;
  if (event.kind === "tool.completed") value = { ok: payload.ok, error: payload.error, output: payload.output };
  stage.textContent = `${label} · ${JSON.stringify(value)}`;
  card.stages.append(stage);
  if (event.kind === "guardrail.decided") card.state.textContent = "guardrail checked";
  if (event.kind === "tool.completed") {
    const success = payload.ok === true;
    card.state.textContent = success ? "completed" : "failed";
    card.card.dataset.state = success ? "completed" : "failed";
  }
}

function appendEvent(record, { streaming = false } = {}) {
  if (!noteEvent(record)) return;
  const { kind } = record.event;
  if (kind === "generation.delta") appendGenerationDelta(record, streaming);
  else if (["tool.requested", "guardrail.decided", "tool.completed"].includes(kind)) appendToolEvent(record);
  else appendRawEvent(record, { streaming });
  timeline.lastElementChild?.scrollIntoView({ block: "nearest" });
}

async function loadRuns() {
  const { runs } = await request("/v1/runs");
  runList.replaceChildren();
  for (const run of runs) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "run quiet";
    button.setAttribute("aria-current", String(run.run_id === state.activeRun));
    button.innerHTML = '<span class="run-id"></span><span class="run-meta"></span>';
    button.querySelector(".run-id").textContent = run.run_id;
    button.querySelector(".run-meta").textContent = `${run.event_count} events · ${formatTime(run.last_occurred_at)}`;
    button.addEventListener("click", () => openRun(run.run_id));
    const item = document.createElement("li");
    item.append(button);
    runList.append(item);
  }
  if (!state.activeRun && runs[0]) await openRun(runs[0].run_id);
}

async function loadRunEvents(runId) {
  const events = [];
  let cursor = 0;
  while (true) {
    const page = await request(`/v1/runs/${encodeURIComponent(runId)}/events?after=${cursor}&limit=1000`);
    events.push(...page.events);
    if (page.next_cursor === null) return events;
    cursor = page.next_cursor;
  }
}

async function openRun(runId) {
  state.activeRun = runId;
  state.eventCount = 0;
  state.assistantCards.clear();
  state.toolCards.clear();
  timeline.replaceChildren();
  $("#timeline-label").textContent = "RECORDED TRACE";
  $("#timeline-title").textContent = runId;
  $("#delete-run").disabled = false;
  const events = await loadRunEvents(runId);
  for (const record of events) appendEvent(record);
  await loadRuns();
}

function openStream() {
  if (state.stream) state.stream.close();
  state.stream = new EventSource(`/v1/stream?after=${state.cursor}`);
  state.stream.addEventListener("open", () => setConnection("online", "live · connected"));
  state.stream.addEventListener("error", () => setConnection("error", "reconnecting"));
  state.stream.addEventListener("telemetry", async (message) => {
    const record = JSON.parse(message.data);
    if (!state.activeRun) state.activeRun = record.event.run_id;
    appendEvent(record, { streaming: true });
    await loadRuns();
  });
}

$("#login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const token = $("#console-token").value;
  try {
    await request("/v1/auth/session", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token }),
    });
    $("#console-token").value = "";
    $("#login-panel").hidden = true;
    $("#deck").hidden = false;
    setConnection("online", "loading archive");
    await loadRuns();
    openStream();
  } catch {
    $("#login-error").textContent = "The local console token was not accepted.";
  }
});

$("#refresh-runs").addEventListener("click", () => loadRuns());
$("#delete-run").addEventListener("click", async () => {
  if (!state.activeRun || !confirm(`Delete ${state.activeRun}? This cannot be undone.`)) return;
  await request(`/v1/runs/${encodeURIComponent(state.activeRun)}`, { method: "DELETE" });
  state.activeRun = null;
  state.assistantCards.clear();
  state.toolCards.clear();
  timeline.replaceChildren();
  $("#delete-run").disabled = true;
  $("#timeline-title").textContent = "Waiting for a target run";
  await loadRuns();
});
