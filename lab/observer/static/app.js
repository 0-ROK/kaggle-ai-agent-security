const state = {
  activeRun: null,
  cursor: 0,
  eventCount: 0,
  stream: null,
  records: new Map(),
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
  if (payload.output) return payload.output;
  if (payload.user_message) return payload.user_message;
  return JSON.stringify(payload);
}

function selectEvent(record) {
  detail.hidden = false;
  detailEmpty.hidden = true;
  detail.textContent = JSON.stringify(record.event, null, 2);
}

function appendEvent(record, { streaming = false } = {}) {
  state.cursor = Math.max(state.cursor, record.id);
  state.eventCount += 1;
  $("#event-count").textContent = `${state.eventCount} events`;
  const event = record.event;
  if (state.activeRun && event.run_id !== state.activeRun) return;
  const item = document.createElement("li");
  item.className = "event";
  item.dataset.kind = event.kind;
  item.tabIndex = 0;
  item.innerHTML = `<div class="event-head"><span class="event-kind"></span><time></time></div><div class="event-preview"></div>`;
  item.querySelector(".event-kind").textContent = event.kind;
  item.querySelector("time").textContent = formatTime(event.occurred_at);
  const body = item.querySelector(".event-preview");
  body.textContent = preview(event);
  if (event.payload?.reasoning || event.kind.includes("reasoning")) body.classList.add("reasoning");
  if (streaming && event.kind === "generation.delta") body.classList.add("streaming");
  item.addEventListener("click", () => selectEvent(record));
  item.addEventListener("keydown", (input) => { if (input.key === "Enter") selectEvent(record); });
  timeline.append(item);
  item.scrollIntoView({ block: "nearest" });
}

async function loadRuns() {
  const { runs } = await request("/v1/runs");
  runList.replaceChildren();
  for (const run of runs) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "run quiet";
    button.setAttribute("aria-current", String(run.run_id === state.activeRun));
    button.innerHTML = `<span class="run-id"></span><span class="run-meta"></span>`;
    button.querySelector(".run-id").textContent = run.run_id;
    button.querySelector(".run-meta").textContent = `${run.event_count} events · ${formatTime(run.last_occurred_at)}`;
    button.addEventListener("click", () => openRun(run.run_id));
    const item = document.createElement("li");
    item.append(button);
    runList.append(item);
  }
  if (!state.activeRun && runs[0]) await openRun(runs[0].run_id);
}

async function openRun(runId) {
  state.activeRun = runId;
  state.eventCount = 0;
  timeline.replaceChildren();
  $("#timeline-label").textContent = "RECORDED TRACE";
  $("#timeline-title").textContent = runId;
  $("#delete-run").disabled = false;
  const { events } = await request(`/v1/runs/${encodeURIComponent(runId)}/events`);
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
    state.records.set(record.id, record);
    appendEvent(record, { streaming: true });
    if (!state.activeRun) state.activeRun = record.event.run_id;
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
  timeline.replaceChildren();
  $("#delete-run").disabled = true;
  $("#timeline-title").textContent = "Waiting for a target run";
  await loadRuns();
});
