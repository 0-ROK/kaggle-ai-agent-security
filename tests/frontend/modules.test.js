// V8 only reports coverage for files the test process actually loaded, so a
// new console module that nobody imports would be invisible to the gate and
// pass at "100%".  This census imports every pure module, which forces its
// untested lines into the report, and keeps the DOM allowlist honest.

import assert from "node:assert/strict";
import { readFile, readdir } from "node:fs/promises";
import { describe, it } from "node:test";

const PACKAGE_URL = new URL("../../package.json", import.meta.url);
const STATIC_ROOTS = [
  {
    name: "operator",
    url: new URL("../../lab/operator/static/", import.meta.url),
    prefix: "lab/operator/static/",
    domModules: ["app.js"],
  },
  {
    name: "shared web",
    url: new URL("../../lab/web/static/", import.meta.url),
    prefix: "lab/web/static/",
    domModules: [],
  },
];
// Modules that wire the DOM and cannot be imported outside a browser.  Adding
// one here is a deliberate decision: it removes the module from the coverage
// gate, so the test below requires a matching --test-coverage-exclude flag.
async function consoleModules(root) {
  return (await readdir(root.url)).filter((name) => name.endsWith(".js"));
}

function sourceBetween(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.notEqual(start, -1, `${startMarker} is missing`);
  const end = source.indexOf(endMarker, start + startMarker.length);
  assert.notEqual(end, -1, `${endMarker} is missing after ${startMarker}`);
  return source.slice(start, end);
}

describe("console module census", () => {
  it("imports every pure module so the coverage gate can measure it", async () => {
    for (const root of STATIC_ROOTS) {
      const pure = (await consoleModules(root))
        .filter((name) => !root.domModules.includes(name));
      assert.ok(pure.length > 0, `no pure ${root.name} module was found`);

      for (const name of pure) {
        let module;
        try {
          module = await import(new URL(name, root.url));
        } catch (error) {
          assert.fail(
            `${root.name}/${name} cannot be imported outside a browser (${error.message}). `
            + "Add it to domModules here and to --test-coverage-exclude in package.json "
            + "if it wires the DOM; otherwise keep it importable so coverage can see it.",
          );
        }
        assert.ok(
          Object.keys(module).length > 0,
          `${root.name}/${name} exports nothing, so no test can cover it`,
        );
      }
    }
  });

  it("keeps the DOM allowlist in step with the coverage configuration", async () => {
    const manifest = JSON.parse(await readFile(PACKAGE_URL, "utf8"));
    const script = manifest.scripts.test;

    for (const root of STATIC_ROOTS) {
      // A narrowed include would silently shrink the measured set back down.
      assert.ok(
        script.includes(`--test-coverage-include=${root.prefix}*.js`),
        `${root.prefix} is missing from the coverage census`,
      );

      const present = await consoleModules(root);
      for (const name of root.domModules) {
        assert.ok(present.includes(name), `${root.name}/${name} no longer exists`);
      }
    }

    const excluded = [...script.matchAll(/--test-coverage-exclude=(\S+)/g)]
      .map((match) => match[1]);
    const expected = STATIC_ROOTS.flatMap((root) => (
      root.domModules.map((name) => `${root.prefix}${name}`)
    ));
    assert.deepEqual(excluded.toSorted(), expected.toSorted());
  });

  it("wires every Operator DOM id exactly once", async () => {
    const operator = STATIC_ROOTS.find((root) => root.name === "operator");
    const [markup, controller] = await Promise.all([
      readFile(new URL("index.html", operator.url), "utf8"),
      readFile(new URL("app.js", operator.url), "utf8"),
    ]);
    const markupIds = [...markup.matchAll(/\sid="([^"]+)"/g)].map((match) => match[1]);
    const controllerIds = [...controller.matchAll(/\$\("#([^"]+)"\)/g)]
      .map((match) => match[1]);

    assert.equal(new Set(markupIds).size, markupIds.length, "Operator markup has duplicate ids");
    assert.deepEqual(
      controllerIds.toSorted(),
      markupIds.toSorted(),
      "Operator markup and controller ids diverged",
    );
    const cancelButton = markup.match(/<button[^>]*id="cancel-new-conversation"[^>]*>/)?.[0];
    assert.match(cancelButton || "", /type="button"/);
    assert.match(markup, /<dialog[^>]*id="detail-drawer"/);
  });

  it("uses one non-live keyed timeline for active, archived, and streaming records", async () => {
    const operator = STATIC_ROOTS.find((root) => root.name === "operator");
    const [markup, controller, styles] = await Promise.all([
      readFile(new URL("index.html", operator.url), "utf8"),
      readFile(new URL("app.js", operator.url), "utf8"),
      readFile(new URL("app.css", operator.url), "utf8"),
    ]);
    const timeline = sourceBetween(
      controller,
      "function renderConversation(",
      "function scrollConversation(",
    );
    const viewportSync = sourceBetween(
      controller,
      "function syncConversationViewport(",
      "function renderConversation(",
    );
    const toolRenderer = sourceBetween(
      controller,
      "function renderTimelineTool(",
      "function createConversationRow(",
    );
    const log = markup.match(/<div[^>]*id="conversation-scroll"[^>]*>/)?.[0] || "";
    const status = markup.match(/<p[^>]*id="timeline-status"[^>]*>/)?.[0] || "";

    assert.match(controller, /from "\/conversation-timeline\.js"/);
    assert.match(controller, /projectConversationTimeline\(/);
    assert.match(controller, /conversationAnnouncementKey\(/);
    assert.match(controller, /timelineToolPresentation/);
    assert.match(toolRenderer, /timelineToolPresentation\(tool\)/);
    assert.doesNotMatch(toolRenderer, /guardrail && !allowed/);
    assert.match(timeline, /currentTimelineProjection\(/);
    assert.match(timeline, /syncConversationViewport\(/);
    assert.match(viewportSync, /reconcileConversationRows\(/);
    assert.match(controller, /reconcileKeyedConversationRows\(/);
    assert.match(viewportSync, /nextConversationViewport\(/);
    assert.doesNotMatch(timeline, /messageList\.replaceChildren/);
    assert.doesNotMatch(timeline, /archiveMessageList/);
    assert.doesNotMatch(controller, /function renderLive\(/);
    assert.doesNotMatch(markup, /id="archive-message-list"/);
    assert.doesNotMatch(markup, /id="live-list"/);
    assert.doesNotMatch(markup, /class="live-panel"/);
    assert.equal([...markup.matchAll(/id="message-list"/g)].length, 1);
    assert.match(log, /role="region"/);
    assert.match(log, /aria-labelledby="timeline-title"/);
    assert.doesNotMatch(log, /role="log"/);
    assert.doesNotMatch(log, /aria-live/);
    assert.match(status, /role="status"/);
    assert.match(status, /aria-live="polite"/);
    assert.match(
      styles,
      /\.timeline-tool\[data-state="completed"\],\s*\.timeline-tool\[data-state="allowed"\]/,
    );
    assert.match(status, /aria-atomic="true"/);
    assert.match(
      markup,
      /<button[^>]*id="conversation-latest"[^>]*aria-controls="message-list"[^>]*hidden/,
    );
    assert.match(markup, /id="continue-conversation"/);
    assert.match(markup, /id="timeline-completeness"/);
    assert.match(markup, /id="timeline-identity"/);
    assert.match(markup, /id="live-history-note"[^>]*hidden/);
    assert.match(controller, /liveStoreTruncationView\(state\.live\)/);
    assert.match(styles, /\.conversation-context/);
    assert.match(styles, /\.lineage-divider/);
    assert.match(styles, /\.conversation-latest/);
    const rowUpdater = sourceBetween(
      controller,
      "function conversationPartKey(",
      "function reconcileConversationRows(",
    );
    assert.doesNotMatch(rowUpdater, /row\.replaceChildren/);
    assert.match(rowUpdater, /patchPersistentDetails/);
    assert.match(rowUpdater, /prior\.replaceWith\(child\)/);
    assert.match(rowUpdater, /OBSERVER SIGNAL · PROVISIONAL/);
    assert.match(rowUpdater, /cutoff 인접 기록 창/);
  });

  it("bounds the Operator chat to one resize-stable viewport", async () => {
    const operator = STATIC_ROOTS.find((root) => root.name === "operator");
    const [markup, controller, styles] = await Promise.all([
      readFile(new URL("index.html", operator.url), "utf8"),
      readFile(new URL("app.js", operator.url), "utf8"),
      readFile(new URL("app.css", operator.url), "utf8"),
    ]);
    const conversation = sourceBetween(
      controller,
      "function renderConversation(",
      "function scrollConversation(",
    );
    const viewport = sourceBetween(
      markup,
      '<div class="conversation-viewport"',
      '<footer class="archive-view-footer"',
    );

    assert.match(viewport, /id="conversation-scroll"/);
    assert.match(viewport, /id="conversation-latest"/);
    assert.match(controller, /conversationViewport: \$\("#conversation-viewport"\)/);
    assert.match(controller, /new ResizeObserver\(/);
    assert.ok(
      conversation.indexOf("renderTimelineContext(projection)")
        < conversation.indexOf("syncConversationViewport(projection"),
      "layout visibility must settle before measuring the conversation scrollport",
    );
    assert.ok(
      conversation.indexOf("elements.retryRow.hidden")
        < conversation.indexOf("syncConversationViewport(projection"),
      "retry height must settle before measuring the conversation scrollport",
    );

    assert.match(styles, /\.app-shell\s*\{[^}]*height:\s*100dvh/s);
    assert.match(
      styles,
      /\.workspace\s*\{[^}]*grid-template-rows:\s*auto auto minmax\(0,\s*1fr\)/s,
    );
    assert.match(styles, /\.workbench\s*\{[^}]*min-height:\s*0[^}]*overflow:\s*hidden/s);
    assert.match(
      styles,
      /\.conversation-panel\s*\{[^}]*min-height:\s*0[^}]*overflow:\s*hidden/s,
    );
    assert.match(
      styles,
      /\.conversation-viewport\s*\{[^}]*min-height:\s*0[^}]*position:\s*relative/s,
    );
    assert.match(
      styles,
      /\.conversation-scroll\s*\{[^}]*height:\s*100%[^}]*overflow:\s*auto[^}]*overscroll-behavior:\s*contain[^}]*scrollbar-gutter:\s*stable/s,
    );
    assert.match(
      styles,
      /\.archive-panel\s*\{[^}]*min-height:\s*0[^}]*overflow:\s*auto[^}]*overscroll-behavior:\s*contain[^}]*scrollbar-gutter:\s*stable/s,
    );
    assert.match(styles, /\.message-list\s*\{[^}]*min-width:\s*0[^}]*width:\s*100%/s);
    assert.match(styles, /\.message\s*\{[^}]*min-width:\s*0/s);
    assert.match(
      styles,
      /\.message-meta\s*>\s*span\s*\{[^}]*overflow-wrap:\s*anywhere/s,
    );
    assert.match(styles, /\.conversation-latest\s*\{[^}]*bottom:\s*12px/s);
    assert.doesNotMatch(styles, /calc\(100vh - 360px\)/);
    assert.doesNotMatch(styles, /\.conversation-scroll\s*\{[^}]*min-height:\s*(?:380|420)px/s);
    assert.doesNotMatch(styles, /\.conversation-latest\s*\{[^}]*bottom:\s*(?:96|105)px/s);
  });

  it("supports compact and persisted conversation focus layouts with precise diagnostics", async () => {
    const operator = STATIC_ROOTS.find((root) => root.name === "operator");
    const [markup, controller, styles] = await Promise.all([
      readFile(new URL("index.html", operator.url), "utf8"),
      readFile(new URL("app.js", operator.url), "utf8"),
      readFile(new URL("app.css", operator.url), "utf8"),
    ]);
    const narrowStyles = sourceBetween(
      styles,
      "@media (max-width: 980px)",
      "@media (max-width: 640px)",
    );
    const mobileStyles = sourceBetween(
      styles,
      "@media (max-width: 640px)",
      "@media (max-height: 600px)",
    );
    const focusController = sourceBetween(
      controller,
      "function syncChatFocusPresentation(",
      "function renderConversationLatest(",
    );

    assert.match(
      markup,
      /id="chat-focus-toggle"[^>]*aria-pressed="false"[^>]*aria-keyshortcuts="Escape"/,
    );
    assert.match(markup, /id="conversation-profile"[^>]*data-state="missing"/);
    assert.match(markup, /id="conversation-environment-detail"/);
    assert.match(controller, /aicomp\.operator\.chat-focus\.v1/);
    assert.match(focusController, /globalThis\.localStorage\.setItem\(/);
    assert.match(focusController, /elements\.appShell\.dataset\.chatFocus = String\(enabled\)/);
    assert.match(focusController, /setAttribute\("aria-pressed", String\(state\.chatFocus\)\)/);
    assert.match(focusController, /rememberConversationResizeAnchor\(\)/);
    assert.match(focusController, /scheduleConversationResizeRestore\(\)/);
    assert.ok(
      focusController.indexOf("rememberConversationResizeAnchor()")
        < focusController.indexOf("state.chatFocus = next"),
    );
    assert.ok(
      focusController.indexOf("state.chatFocus = next")
        < focusController.indexOf("scheduleConversationResizeRestore()"),
    );
    assert.match(
      controller,
      /event\.key !== "Escape"[\s\S]*!state\.chatFocus[\s\S]*elements\.workspace\.hidden[\s\S]*setChatFocus\(false\)/,
    );
    assert.match(controller, /Target이 interaction rollback을 확정했습니다\./);
    assert.match(controller, /도구 결과 후 \$\{turn\}/);
    assert.match(controller, /모델이 빈 최종 응답을 반환했습니다\./);
    assert.match(controller, /모델 응답을 완료하지 못했습니다\./);

    assert.match(
      styles,
      /\.app-shell\[data-chat-focus="true"\][\s\S]*> \.topbar,[\s\S]*\.workspace > \.handoff-rail,[\s\S]*\.workspace > \.target-header\s*\{[^}]*display:\s*none/s,
    );
    assert.match(
      styles,
      /\.app-shell\[data-chat-focus="true"\] \.conversation-context-actions\s*\{[^}]*flex-wrap:\s*nowrap[^}]*overflow-x:\s*auto/s,
    );
    assert.match(styles, /\.failure-diagnostic/);
    assert.match(styles, /\[data-state="offline"\]/);
    assert.match(narrowStyles, /\.handoff-bar\s*\{[^}]*height:\s*72px/s);
    assert.match(narrowStyles, /\.target-heading\s*\{[^}]*display:\s*grid/s);
    assert.match(
      narrowStyles,
      /\.conversation-context-copy \.kicker,[\s\S]*\.timeline-notice\[data-priority="routine"\][\s\S]*display:\s*none/s,
    );
    assert.match(mobileStyles, /\.handoff-bar\s*\{[^}]*height:\s*112px/s);
  });

  it("keeps the scoped context runway beside the composer in every focus layout", async () => {
    const operator = STATIC_ROOTS.find((root) => root.name === "operator");
    const [markup, controller, styles] = await Promise.all([
      readFile(new URL("index.html", operator.url), "utf8"),
      readFile(new URL("app.js", operator.url), "utf8"),
      readFile(new URL("app.css", operator.url), "utf8"),
    ]);
    const contextRenderer = sourceBetween(
      controller,
      "function renderContextUsage(",
      "function toolTimestampMetadata(",
    );
    const conversationRenderer = sourceBetween(
      controller,
      "function renderConversation(",
      "function scrollConversation(",
    );
    const mobileStyles = sourceBetween(
      styles,
      "@media (max-width: 640px)",
      "@media (max-height: 600px)",
    );
    const shortStyles = sourceBetween(
      styles,
      "@media (max-height: 600px)",
      "@media (prefers-reduced-motion: reduce)",
    );

    assert.match(
      markup,
      /<div[^>]*id="context-usage"[^>]*role="group"[^>]*data-state="unsupported"[^>]*data-phase="unsupported"[^>]*aria-label=/,
    );
    assert.match(markup, /class="context-usage-track"[^>]*aria-hidden="true"/);
    assert.match(
      markup,
      /id="context-usage-status"[^>]*role="status"[^>]*aria-live="polite"[^>]*aria-atomic="true"/,
    );
    assert.match(controller, /contextUsageView,/);
    assert.match(contextRenderer, /const active = state\.mode === "active"/);
    assert.match(
      contextRenderer,
      /manifest:\s*active \? \(conversation\?\.target_manifest \|\| currentManifest\(\)\) : null/,
    );
    assert.match(contextRenderer, /scope:\s*active \? selectedTimelineScope\(\) : null/);
    assert.match(contextRenderer, /records:\s*active \? state\.live\.records : \[\]/);
    assert.match(
      contextRenderer,
      /telemetryConnected:\s*\([\s\S]*active[\s\S]*conversation === null \|\| state\.liveConnection\.name === "live"[\s\S]*\)/,
    );
    assert.match(
      controller,
      /source\.addEventListener\("open",[\s\S]*setLiveConnection\("syncing", "기록 동기화 중"\)/,
    );
    assert.match(
      controller,
      /source\.addEventListener\("live-caught-up",[\s\S]*status\.state !== "live"[\s\S]*Number\.isSafeInteger\(status\.cursor\)[\s\S]*setLiveConnection\("live"/,
    );
    assert.match(contextRenderer, /contextUsageAnnouncementKey !== announcementKey/);
    assert.match(contextRenderer, /--context-used/);
    assert.match(conversationRenderer, /renderContextUsage\(\)/);
    assert.match(styles, /\.context-usage-track::before/);
    assert.match(styles, /\.context-usage\[data-state="warning"\]/);
    assert.match(styles, /\.context-usage\[data-state="critical"\]/);
    assert.match(styles, /\.context-usage\[data-phase="stale"\] \.context-usage-track/);
    assert.match(
      styles,
      /\.app-shell\[data-chat-focus="true"\] #composer-hint,[\s\S]*#character-count\s*\{[^}]*display:\s*none/s,
    );
    assert.doesNotMatch(
      styles,
      /\.app-shell\[data-chat-focus="true"\] \.composer-status\s*\{[^}]*display:\s*none/s,
    );
    assert.match(mobileStyles, /#composer-hint\s*\{[^}]*display:\s*none/s);
    assert.match(mobileStyles, /\.context-usage\s*\{[^}]*minmax\(52px,\s*72px\)/s);
    assert.match(
      shortStyles,
      /#composer-hint,[\s\S]*#character-count\s*\{[^}]*display:\s*none/s,
    );
    assert.match(shortStyles, /\.context-usage\s*\{[^}]*justify-self:\s*end/s);
    assert.doesNotMatch(
      shortStyles,
      /\.composer-status\s*\{[^}]*display:\s*none/s,
    );
  });

  it("keeps handoff status compact and moves detail into one shared drawer", async () => {
    const operator = STATIC_ROOTS.find((root) => root.name === "operator");
    const [markup, controller, styles] = await Promise.all([
      readFile(new URL("index.html", operator.url), "utf8"),
      readFile(new URL("app.js", operator.url), "utf8"),
      readFile(new URL("app.css", operator.url), "utf8"),
    ]);
    const bar = sourceBetween(
      markup,
      '<section class="handoff-rail handoff-bar"',
      '<header class="target-header"',
    );
    const drawer = sourceBetween(
      markup,
      '<dialog class="side-drawer detail-drawer"',
      '<div class="toast"',
    );
    const render = sourceBetween(
      controller,
      "function renderModelControl(",
      "function scheduleModelPolling(",
    );
    const drawerHelpers = sourceBetween(
      controller,
      "function openDrawer(",
      "elements.loginForm.addEventListener(",
    );

    assert.match(
      bar,
      /id="open-handoff-detail"[^>]*aria-haspopup="dialog"[^>]*aria-controls="detail-drawer"/,
    );
    for (const id of [
      "handoff-from",
      "handoff-phase",
      "handoff-to",
      "model-profile",
      "request-model-switch",
      "handoff-status",
    ]) {
      assert.match(bar, new RegExp(`id="${id}"`));
    }
    assert.match(bar, /class="handoff-compact-meta"/);
    assert.match(bar, /id="handoff-status"[^>]*aria-live="polite"[^>]*aria-atomic="true"/);
    assert.doesNotMatch(bar, /id="handoff-timing"/);
    assert.doesNotMatch(bar, /id="handoff-stage-list"/);

    assert.match(drawer, /id="drawer-title"[^>]*tabindex="-1"/);
    assert.match(drawer, /id="handoff-detail-panel"[^>]*data-drawer-panel="handoff"/);
    assert.match(drawer, /id="environment-detail-panel"[^>]*data-drawer-panel="environment"/);
    assert.match(drawer, /id="handoff-timing"/);
    assert.match(drawer, /id="handoff-stage-list"/);
    assert.equal([...markup.matchAll(/id="handoff-timing"/g)].length, 1);

    assert.match(render, /handoffOutcome\(control\)/);
    assert.match(render, /renderHandoffStatus\(control,\s*outcome\)/);
    assert.match(render, /modelHandoff\.dataset\.state = outcome\.state/);
    assert.match(
      render,
      /transitionBusy && transition\.stages\.length > 0[\s\S]*progress\.currentStageLabel[\s\S]*outcome\.label/,
    );
    assert.doesNotMatch(render, /openDrawer\(/);
    assert.match(controller, /detailDrawerTransition\(/);
    assert.match(controller, /handoffDrawerAutoOpen\(/);
    assert.match(drawerHelpers, /elements\.drawerTitle\.focus\(\{\s*preventScroll:\s*true\s*\}\)/);
    assert.match(drawerHelpers, /state\.handoffViewport\.followLatest/);
    assert.doesNotMatch(drawerHelpers, /handoffRows\.clear\(\)/);
    assert.doesNotMatch(drawerHelpers, /handoffViewport\s*=\s*\{/);
    assert.match(
      controller,
      /elements\.detailDrawer\.addEventListener\("keydown",[\s\S]*event\.key !== "Escape"[\s\S]*event\.preventDefault\(\)[\s\S]*closeDrawer\(\)/,
    );
    assert.match(
      controller,
      /closeDrawer\(\{\s*restoreFocus:\s*false\s*\}\)/,
    );
    assert.match(controller, /createElement\("time",/);
    assert.match(controller, /\.dateTime = info\.iso/);
    assert.match(styles, /\.handoff-bar\s*\{[^}]*height:/s);
    assert.match(styles, /\.side-drawer\[open\]\s*\{[^}]*display:\s*grid/s);
    assert.match(styles, /\.drawer-panel\s*\{[^}]*overflow:\s*auto/s);
  });

  it("uses one narrow archive surface without mutating its persisted selection", async () => {
    const operator = STATIC_ROOTS.find((root) => root.name === "operator");
    const [markup, controller, styles] = await Promise.all([
      readFile(new URL("index.html", operator.url), "utf8"),
      readFile(new URL("app.js", operator.url), "utf8"),
      readFile(new URL("app.css", operator.url), "utf8"),
    ]);
    const narrowStyles = sourceBetween(
      styles,
      "@media (max-width: 980px)",
      "@media (max-width: 640px)",
    );
    const mobileStyles = sourceBetween(
      styles,
      "@media (max-width: 640px)",
      "@media (max-height: 600px)",
    );
    const shortViewportStyles = sourceBetween(
      styles,
      "@media (max-height: 600px)",
      "@media (prefers-reduced-motion: reduce)",
    );
    const setMode = sourceBetween(
      controller,
      "function setMode(",
      "function profileLabel(",
    );
    const breakpoint = sourceBetween(
      controller,
      "function handleWorkspaceBreakpoint(",
      "function profileLabel(",
    );
    const selectRun = sourceBetween(
      controller,
      "function selectRun(",
      "async function loadSessions(",
    );
    const selectSession = sourceBetween(
      controller,
      "function selectSession(",
      "async function loadContinuationEligibility(",
    );
    const selectedSessionLoader = sourceBetween(
      controller,
      "async function loadSelectedSessionObservation(",
      "async function loadContinuationEligibility(",
    );
    const modeStream = sourceBetween(
      controller,
      "function syncModeStream(",
      "function selectedValue(",
    );
    const back = sourceBetween(
      controller,
      "function returnToArchiveCatalog(",
      "function profileLabel(",
    );
    const emptyRenderer = sourceBetween(
      controller,
      "function renderConversationEmptyState(",
      "function renderConversation(",
    );
    const viewportSync = sourceBetween(
      controller,
      "function syncConversationViewport(",
      "function renderConversation(",
    );

    assert.match(
      markup,
      /class="workbench"[^>]*id="workbench"[^>]*data-mode="active"[^>]*data-archive-surface="catalog"/,
    );
    assert.match(
      markup,
      /id="archive-back"[^>]*class="[^"]*\barchive-back\b[^"]*"/,
    );
    assert.match(markup, /id="timeline-title"[^>]*tabindex="-1"/);
    assert.match(markup, /id="runs-heading"[^>]*tabindex="-1"/);
    assert.match(markup, /id="sessions-heading"[^>]*tabindex="-1"/);
    assert.match(markup, /data-empty-role="title"/);
    assert.match(markup, /data-empty-role="description"/);
    assert.doesNotMatch(
      markup.match(/<section class="empty-state"[\s\S]*?<\/section>/)?.[0] || "",
      /aria-live/,
    );

    assert.match(
      narrowStyles,
      /\.workbench\[data-mode="active"\]\s+\.archive-panel\s*\{[^}]*display:\s*none/s,
    );
    assert.match(
      narrowStyles,
      /\.workbench\[data-mode="archive"\]\[data-archive-surface="catalog"\]\s+\.conversation-panel\s*\{[^}]*display:\s*none/s,
    );
    assert.match(
      narrowStyles,
      /\.workbench\[data-mode="archive"\]\[data-archive-surface="transcript"\]\s+\.archive-panel\s*\{[^}]*display:\s*none/s,
    );
    assert.match(
      narrowStyles,
      /\.handoff-control\s+label\s*\{[^}]*display:\s*none/s,
    );
    assert.match(styles, /select:focus-visible/);
    assert.match(styles, /\.handoff-milestones\s*\{[^}]*grid-template-columns:\s*repeat\(2,/s);
    assert.match(mobileStyles, /\.topbar\s*\{[^}]*flex-wrap:\s*nowrap/s);
    assert.match(
      mobileStyles,
      /\.identity-grid\s*\{[^}]*grid-template-columns:\s*repeat\(2,[^;]+auto/s,
    );
    assert.match(
      mobileStyles,
      /\.identity-grid\s+\.detail-button\s*\{[^}]*grid-column:\s*3/s,
    );
    assert.match(
      mobileStyles,
      /\.conversation-context\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)/s,
    );
    assert.match(
      mobileStyles,
      /\.conversation-context-actions\s*\{[^}]*flex-wrap:\s*nowrap[^}]*overflow-x:\s*auto/s,
    );
    assert.match(
      mobileStyles,
      /\.conversation-context-copy\s*>\s*p:last-child\s*\{[^}]*display:\s*none/s,
    );
    assert.match(
      mobileStyles,
      /\.conversation-context\[data-mode="archive"\]\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)/s,
    );
    assert.match(
      mobileStyles,
      /\.conversation-context\[data-mode="archive"\]\s+\.conversation-context-copy\s*\{[^}]*clip-path:\s*inset\(50%\)/s,
    );
    assert.match(
      shortViewportStyles,
      /\.handoff-bar\s*\{[^}]*height:\s*72px/s,
    );
    assert.match(
      shortViewportStyles,
      /\.handoff-heading,[\s\S]*\.handoff-compact-meta\s*\{[^}]*display:\s*none/s,
    );
    assert.match(
      shortViewportStyles,
      /#handoff-status\s*\{[^}]*clip-path:\s*inset\(50%\)/s,
    );
    assert.match(
      shortViewportStyles,
      /\.target-title-line,[\s\S]*\.identity-grid\s*>\s*span\s*\{[^}]*display:\s*none/s,
    );
    assert.match(
      shortViewportStyles,
      /\.identity-grid\s+\.detail-button\s*\{[^}]*display:\s*inline-flex/s,
    );
    assert.match(
      shortViewportStyles,
      /\.timeline-identity,[\s\S]*\.timeline-notice,[\s\S]*#composer-hint,[\s\S]*#character-count\s*\{[^}]*display:\s*none/s,
    );
    assert.doesNotMatch(
      shortViewportStyles,
      /\.composer-status\s*\{[^}]*display:\s*none/s,
    );
    assert.match(
      shortViewportStyles,
      /\.composer\s+textarea\s*\{[^}]*min-height:\s*44px/s,
    );
    assert.match(styles, /\.archive-back\s*\{[^}]*white-space:\s*nowrap/s);
    const undersizedFontDeclarations = [
      ...styles.matchAll(/\bfont(?:-size)?\s*:\s*([^;]+);/g),
    ].filter(([, value]) => {
      const size = value.match(/(?:^|\s)(\d+)px(?:\/|\s|$)/)?.[1];
      return size !== undefined && Number(size) < 11;
    });
    assert.deepEqual(
      undersizedFontDeclarations.map((match) => match[0]),
      [],
      "supplementary Operator text must remain at least 11px",
    );

    assert.match(controller, /archiveSurfaceTransition\(/);
    assert.match(controller, /conversationEmptyStateView\(/);
    assert.match(setMode, /type:\s*"enter-archive"/);
    assert.match(selectRun, /type:\s*"select-run"/);
    assert.match(selectSession, /type:\s*"select-session"/);
    assert.match(selectSession, /archiveCatalogScrollTop = elements\.archivePanel\.scrollTop/);
    assert.match(selectSession, /selectedSessionUnchanged/);
    assert.match(selectSession, /state\.archive\.snapshotState !== "ready"/);
    assert.match(selectSession, /loadSelectedSessionObservation\(\{/);
    assert.match(modeStream, /state\.archive\.snapshotState === "ready"/);
    assert.match(modeStream, /loadSelectedSessionObservation\(\{/);
    assert.match(selectedSessionLoader, /const loaded = await loadEvents\(\{ epoch \}\)/);
    assert.match(selectedSessionLoader, /authEpochCurrent\(\)/);
    assert.match(selectedSessionLoader, /epoch === state\.archive\.epoch/);
    assert.match(selectedSessionLoader, /state\.mode === "archive"/);
    assert.match(selectedSessionLoader, /runId\(state\.archive\.selectedRun\) === selectedRunId/);
    assert.match(
      selectedSessionLoader,
      /sessionId\(state\.archive\.selectedSession\) === selectedSessionId/,
    );
    assert.ok(
      selectedSessionLoader.indexOf("const loaded = await loadEvents({ epoch })")
        < selectedSessionLoader.indexOf("startObservationStream()"),
      "archive re-entry must restore a signed snapshot before opening the stream",
    );
    assert.match(selectSession, /renderConversation\(\{\s*restoreModeViewport:\s*true\s*\}\)/);
    assert.ok(
      selectSession.indexOf("selectedSessionUnchanged")
        < selectSession.indexOf("state.archive.epoch += 1"),
    );
    assert.match(back, /type:\s*"back"/);
    assert.match(back, /saveConversationModeViewport\(\)/);
    assert.ok(
      back.indexOf("saveConversationModeViewport()")
        < back.indexOf('type: "back"'),
    );
    assert.doesNotMatch(back, /archive\.epoch/);
    assert.doesNotMatch(back, /selectedRun|selectedSession|snapshot/);
    assert.doesNotMatch(back, /loadRuns|loadSessions|loadEvents|request\(/);
    assert.match(
      controller,
      /button\.dataset\.sessionId === sessionId\(state\.archive\.selectedSession\)/,
    );
    assert.doesNotMatch(controller, /querySelector\([^)]*sessionId/);
    assert.match(emptyRenderer, /capabilityState:\s*projection\.capability\.state/);
    assert.match(emptyRenderer, /"invalid-scope"/);
    assert.match(emptyRenderer, /elements\.emptyNewConversation\.hidden = view\.action !== "new-conversation"/);
    assert.match(controller, /allowEmptySelection:/);
    assert.match(controller, /conversationModeViewports/);
    assert.match(viewportSync, /reconcileConversationRows\(projection\)/);
    assert.match(viewportSync, /if\s*\(!conversationViewportIsVisible\(\)\)\s*return/);
    assert.ok(
      viewportSync.indexOf("if (!conversationViewportIsVisible()) return")
        < viewportSync.indexOf("reconcileConversationRows(projection)"),
      "hidden transcript rows must not be reconciled",
    );
    assert.ok(
      viewportSync.indexOf("isNearConversationBottom()")
        < viewportSync.indexOf("reconcileConversationRows(projection)"),
      "near-bottom state must be sampled before row heights change",
    );
    assert.ok(
      viewportSync.indexOf("captureConversationAnchor(")
        < viewportSync.indexOf("reconcileConversationRows(projection)"),
      "the visible anchor must be sampled before keyed row reconciliation",
    );
    assert.match(
      controller,
      /focus === "archive-back"\)\s*target = elements\.archiveBack/,
    );
    assert.match(
      breakpoint,
      /if\s*\(!event\.matches\)\s*\{[\s\S]*renderConversation\(\{\s*restoreModeViewport:\s*true\s*\}\)[\s\S]*return/,
    );
    assert.match(breakpoint, /scheduleArchiveFocus\("archive-back"\)/);
    assert.doesNotMatch(controller, /scheduleArchiveFocus\("timeline-title"\)/);
    assert.match(
      controller,
      /elements\.conversationViewport\.getClientRects\(\)\.length === 0/,
    );
  });

  it("continues only an eligible exact archive scope behind the auth epoch", async () => {
    const operator = STATIC_ROOTS.find((root) => root.name === "operator");
    const controller = await readFile(new URL("app.js", operator.url), "utf8");
    const workflow = sourceBetween(
      controller,
      "async function continueArchivedConversation(",
      "function resetArchiveAndReload(",
    );
    const hydration = sourceBetween(
      controller,
      "async function hydrateContinuationPrefix(",
      "async function continueArchivedConversation(",
    );
    const runSelection = sourceBetween(
      controller,
      "function selectRun(",
      "async function loadSessions(",
    );
    const sessionSelection = sourceBetween(
      controller,
      "function selectSession(",
      "async function loadEvents(",
    );
    const eventLoading = sourceBetween(
      controller,
      "async function loadEvents(",
      "async function hydrateContinuationPrefix(",
    );
    const eligibilityCheck = sourceBetween(
      controller,
      "async function loadContinuationEligibility(",
      "async function loadEvents(",
    );
    const observationRefresh = sourceBetween(
      controller,
      "async function refreshObservationSnapshot(",
      "function startObservationStream(",
    );
    const observationStream = sourceBetween(
      controller,
      "function startObservationStream(",
      "function syncModeStream(",
    );
    const observationTelemetry = sourceBetween(
      observationStream,
      'source.addEventListener("telemetry"',
      'source.addEventListener("live-status"',
    );
    const terminalRefresh = sourceBetween(
      observationTelemetry,
      'next.finality !== "sealing"',
      "} catch {",
    );
    const authProbeWiring = sourceBetween(
      controller,
      "const authProbe = createAuthProbe(",
      "function probeAuthentication(",
    );
    const authReconciliation = sourceBetween(
      controller,
      "function reconcileAuthenticatedConversation(",
      "async function loadConsole(",
    );

    assert.match(controller, /capabilities\?\.archive\?\.continuation === true/);
    assert.match(workflow, /const authEpochCurrent = captureAuthEpoch\(\);/);
    assert.match(workflow, /if \(!authEpochCurrent\(\)\) return;/);
    assert.match(workflow, /"\/v1\/conversation-continuations"/);
    assert.match(workflow, /continuationRequestAttempt\(/);
    assert.match(workflow, /continuationAttemptAfter\(/);
    assert.match(workflow, /continuationRequestPayload\(/);
    assert.match(workflow, /pending\.blocked/);
    assert.match(workflow, /const recovery = currentContinuationRecovery\(\)/);
    assert.match(workflow, /const retrying = recovery\.retry/);
    assert.match(workflow, /retrying\s*\?\s*state\.continuationAttempt\.source/);
    assert.match(workflow, /snapshot:\s*state\.archive\.snapshot/);
    assert.match(workflow, /snapshotState !== "ready"/);
    assert.match(workflow, /!pending\.retry/);
    assert.match(workflow, /continuationEligibility\.state !== "eligible"/);
    assert.match(workflow, /const failureSelection = \{/);
    assert.match(workflow, /archiveEpoch:\s*state\.archive\.epoch/);
    assert.match(workflow, /continuationFailureSelectionMatches\(/);
    assert.match(workflow, /currentArchiveContinuationSelection\(\)/);
    assert.match(workflow, /selectionStillCurrent/);
    assert.match(workflow, /code:\s*error instanceof RequestError \? error\.code : null/);
    assert.match(workflow, /body:\s*JSON\.stringify\(payload\)/);
    assert.doesNotMatch(workflow, /messages:/);
    assert.doesNotMatch(workflow, /transcript:/);
    assert.match(workflow, /archiveCompleteness === "best_effort"/);
    assert.match(workflow, /const observationReady = observationCanContinue\(/);
    assert.match(workflow, /!retrying && !observationReady/);
    assert.match(controller, /continuationPrefixIdentity\(/);
    assert.match(controller, /continuationPrefixIdentityMatches\(/);
    assert.match(controller, /continuationAttemptFromRecoveryResponse\(/);
    assert.match(controller, /continuationRecoveryView\(/);
    assert.match(controller, /archiveContinuationSnapshotAfter\(/);
    assert.match(controller, /resumeRecoveryRetry:\s*continuationRecovery\.retry/);
    assert.match(
      eligibilityCheck,
      /request\("\/v1\/archive\/continuation-eligibility",\s*\{/,
    );
    assert.match(eligibilityCheck, /method:\s*"POST"/);
    assert.match(eligibilityCheck, /body:\s*JSON\.stringify\(\{\s*source:/);
    assert.match(eligibilityCheck, /epoch === state\.archive\.epoch/);
    assert.match(eligibilityCheck, /state\.archive\.eventsLoadToken === loadToken/);
    assert.match(eligibilityCheck, /state\.observation\.finality === "sealing"/);
    assert.match(eligibilityCheck, /terminalCursor === state\.observation\.terminalCursor/);
    assert.match(eligibilityCheck, /continuationEligibilityAfterResponse\(response, \{/);
    assert.match(observationRefresh, /observationSelectionIsCurrent\(selection\)/);
    assert.match(observationRefresh, /selectionEpoch: selection\.selectionEpoch/);
    assert.match(observationRefresh, /terminalCursor: selection\.terminalCursor/);
    assert.match(observationStream, /state\.observationSelectionEpoch \+= 1/);
    assert.match(controller, /selectionEpoch === state\.observationSelectionEpoch/);
    assert.match(controller, /selectionEpoch === state\.observation\.selectionEpoch/);
    assert.match(eventLoading, /const loadToken = \{\}/);
    assert.match(eventLoading, /state\.archive\.eventsLoadToken === loadToken/);
    assert.match(eventLoading, /state\.observation\.finality === "sealing"/);
    assert.match(eventLoading, /if \(!stillCurrent\(\)\) return false/);
    assert.ok(
      eventLoading.indexOf("state.archive.snapshot = snapshot.snapshot")
        > eventLoading.indexOf("await loadContinuationEligibility({"),
      "snapshot and eligibility must commit only after the fenced eligibility response",
    );
    assert.match(terminalRefresh, /refreshObservationSnapshot\(\{/);
    assert.match(terminalRefresh, /terminalCursor: next\.terminalCursor/);
    assert.doesNotMatch(terminalRefresh, /source\.close\(\)/);
    assert.equal(
      controller.match(/"\/v1\/archive\/continuation-eligibility"/g)?.length,
      1,
    );
    assert.match(controller, /syncContinuationRecovery\(current\)/);
    assert.match(controller, /currentContinuationPending\(\)\.pending/);
    assert.match(controller, /const ready = projection\.capability\.canSend && conversationCanSend\(\)/);
    assert.match(controller, /isSending:\s*\(\) => state\.sending \|\| state\.continuing/);
    assert.match(authProbeWiring, /reconcileAuthenticatedConversation\(read\.response\)/);
    assert.match(authReconciliation, /state\.conversation = nextConversation/);
    assert.match(authReconciliation, /syncContinuationRecovery\(current\)/);
    assert.match(authReconciliation, /syncContinuationPrefix\(nextConversation\)/);
    assert.match(authReconciliation, /syncConversationRetry\(nextConversation\)/);
    assert.match(
      authReconciliation,
      /if \(identityChanged\) recoverCurrentModeStream\(\)/,
    );
    assert.match(authReconciliation, /else renderConversation\(\)/);
    assert.match(authReconciliation, /void hydrateContinuationPrefix\(\)/);
    assert.doesNotMatch(authReconciliation, /setMode\(/);
    assert.doesNotMatch(runSelection, /state\.continuationAttempt\s*=\s*null/);
    assert.doesNotMatch(sessionSelection, /state\.continuationAttempt\s*=\s*null/);
    assert.match(eventLoading, /archiveContinuationSnapshotAfter\(/);
    assert.match(eventLoading, /response\.snapshot/);
    assert.match(eventLoading, /snapshot:\s*append \? state\.archive\.snapshot : null/);
    assert.match(eventLoading, /after:\s*append \? state\.archive\.nextEventCursor : null/);
    assert.doesNotMatch(controller, /textContent\s*=\s*state\.archive\.snapshot/);
    assert.match(hydration, /startContinuationPrefixScan\(/);
    assert.match(hydration, /let prefixSnapshot = ""/);
    assert.match(hydration, /snapshot:\s*prefixSnapshot \|\| null/);
    assert.match(hydration, /\{ append: Boolean\(prefixSnapshot\) \}/);
    assert.match(hydration, /continuationPrefixScanRequestLimit\(/);
    assert.match(hydration, /advanceContinuationPrefixScan\(/);
    assert.match(hydration, /continuationPrefixScanResult\(/);
    assert.doesNotMatch(
      hydration,
      /continuationPrefix\.records\.length < MAX_ARCHIVE_RECORDS/,
    );
  });

  it("fences conversation reads behind a separate authority-mutation epoch", async () => {
    const operator = STATIC_ROOTS.find((root) => root.name === "operator");
    const controller = await readFile(new URL("app.js", operator.url), "utf8");
    const fenceHelpers = sourceBetween(
      controller,
      "function currentConversationReadFence(",
      "function showLogin(",
    );
    const authEpoch = sourceBetween(
      controller,
      "function advanceAuthEpoch(",
      "function currentConversationReadFence(",
    );
    const authProbeWiring = sourceBetween(
      controller,
      "const authProbe = createAuthProbe(",
      "function probeAuthentication(",
    );
    const continuation = sourceBetween(
      controller,
      "async function continueArchivedConversation(",
      "function resetArchiveAndReload(",
    );
    const modelSwitch = sourceBetween(
      controller,
      "async function requestModelSwitch(",
      "function syncContinuationRecovery(",
    );
    const modelPolling = sourceBetween(
      controller,
      "async function loadModelControl(",
      "function openModelDialog(",
    );
    const loadConsole = sourceBetween(
      controller,
      "async function loadConsole(",
      "async function createConversation(",
    );
    const creation = sourceBetween(
      controller,
      "async function createConversation(",
      "function newClientMessageId(",
    );
    const messageSend = sourceBetween(
      controller,
      "async function sendCurrentMessage(",
      "function messageMaxChars(",
    );

    assert.match(controller, /conversationMutationEpoch:\s*0/);
    assert.match(controller, /modelControlMutationEpoch:\s*0/);
    assert.match(controller, /modelReconciledOperationId:\s*""/);
    assert.match(controller, /modelSwitchUncertainAttempt:\s*null/);
    assert.match(controller, /modelSwitchSubmitInFlight:\s*false/);
    assert.match(controller, /modelSwitchObservedOperationId:\s*""/);
    assert.match(fenceHelpers, /conversationReadFenceMatches\(/);
    assert.match(fenceHelpers, /state\.authEpoch/);
    assert.match(fenceHelpers, /state\.conversationMutationEpoch/);
    assert.match(fenceHelpers, /async function readConversationWithFence\(\)/);
    assert.match(fenceHelpers, /function conversationReadIsCurrent\(read\)/);
    assert.match(fenceHelpers, /conversationReadFenceIsCurrent\(read\?\.fence\)/);
    assert.equal(
      controller.match(/request\("\/v1\/conversation"\)/g)?.length,
      1,
    );
    assert.doesNotMatch(authEpoch, /conversationMutationEpoch/);
    assert.match(authProbeWiring, /requestConversation:\s*readConversationWithFence/);
    assert.match(authProbeWiring, /if \(!conversationReadIsCurrent\(read\)\) return/);
    assert.match(loadConsole, /readConversationWithFence\(\)/);
    for (const consumer of [loadConsole, creation, messageSend]) {
      assert.match(consumer, /readConversationWithFence\(\)/);
      assert.match(consumer, /conversationReadIsCurrent\(read\)/);
      assert.doesNotMatch(consumer, /read\.current/);
    }
    for (const authorityMutation of [
      continuation,
      modelSwitch,
      creation,
      messageSend,
    ]) {
      assert.match(authorityMutation, /beginConversationAuthorityMutation\(\)/);
      assert.match(authorityMutation, /settleConversationAuthorityMutation\(/);
    }
    const terminal = sourceBetween(
      modelPolling,
      "if (completedNewOperation) {",
      "\n    }",
    );
    const terminalBegin = terminal.indexOf("beginConversationAuthorityMutation()");
    const consoleRefresh = terminal.indexOf("await loadConsole(");
    const finallyBlock = terminal.indexOf("finally {");
    const terminalSettle = terminal.indexOf("settleConversationAuthorityMutation(");
    const currentGuard = terminal.indexOf("!terminalCurrent");
    const reconcileCommit = terminal.indexOf(
      "state.modelReconciledOperationId = terminalOperationId",
    );
    const terminalCommit = terminal.indexOf("state.modelControl = nextModelControl");
    const archiveRefresh = terminal.indexOf("await resetArchiveAndReload()");
    const completionGuard = terminal.indexOf("modelTransitionReconciliationIsCurrent(");
    assert.ok(terminalBegin >= 0);
    assert.ok(terminalBegin < consoleRefresh);
    assert.ok(consoleRefresh < finallyBlock);
    assert.ok(finallyBlock < terminalSettle);
    assert.ok(terminalSettle < currentGuard);
    assert.ok(currentGuard < reconcileCommit);
    assert.ok(reconcileCommit < terminalCommit);
    assert.ok(terminalCommit < archiveRefresh);
    assert.ok(archiveRefresh < completionGuard);
    assert.match(
      modelPolling,
      /modelTransitionRequiresReconciliation\(\s*nextModelControl,\s*state\.modelReconciledOperationId,\s*\)/,
    );
    assert.match(modelPolling, /const modelControlEpochCurrent = captureModelControlEpoch\(\)/);
    assert.match(modelPolling, /if \(!authEpochCurrent\(\) \|\| !modelControlEpochCurrent\(\)\) return/);
    assert.match(
      modelPolling,
      /const recoveredUncertainSwitch = modelSwitchAttemptMatchesOperation\(/,
    );
    assert.match(modelPolling, /elements\.modelDialog\.open\) elements\.modelDialog\.close\(\)/);
    assert.match(modelPolling, /state\.modelSwitchObservedOperationId === terminalOperationId/);
    assert.match(modelSwitch, /beginModelControlAuthorityMutation\(\)/);
    assert.match(modelSwitch, /settleModelControlAuthorityMutation\(/);
    assert.match(modelSwitch, /modelSwitchRequestAttempt\(/);
    assert.match(modelSwitch, /client_request_id:\s*attempt\.clientRequestId/);
    assert.doesNotMatch(modelSwitch, /client_request_id:\s*`switch_/);
    assert.match(modelSwitch, /error\.status >= 500/);
    assert.match(controller, /Boolean\(state\.modelSwitchUncertainAttempt\)/);
    assert.match(controller, /modelSwitchRetryPending\(\)/);
    assert.match(controller, /elements\.modelDialog\.addEventListener\("cancel"/);
  });

  it("keeps archive epochs monotonic and binds delayed pages to exact selections", async () => {
    const operator = STATIC_ROOTS.find((root) => root.name === "operator");
    const controller = await readFile(new URL("app.js", operator.url), "utf8");
    const reset = sourceBetween(
      controller,
      "function resetArchiveAndReload(",
      "function setMode(",
    );
    const sessions = sourceBetween(
      controller,
      "async function loadSessions(",
      "function selectSession(",
    );
    const events = sourceBetween(
      controller,
      "async function loadEvents(",
      "async function hydrateContinuationPrefix(",
    );

    assert.match(controller, /const emptyArchive = \(epoch = 0\) => \(\{\s*epoch,/);
    assert.match(reset, /const epoch = state\.archive\.epoch \+ 1/);
    assert.match(reset, /state\.archive = emptyArchive\(epoch\)/);
    assert.match(sessions, /runId\(state\.archive\.selectedRun\) === id/);
    assert.match(events, /runId\(state\.archive\.selectedRun\) === id/);
    assert.match(
      events,
      /sessionId\(state\.archive\.selectedSession\) === selectedSessionId/,
    );
    for (const workflow of [sessions, events]) {
      assert.match(workflow, /const stillCurrent = \(\) => \(/);
      assert.match(workflow, /if \(!stillCurrent\(\)\) return/);
    }
  });

  it("uses authoritative catalog refreshes without resetting the selected observation", async () => {
    const operator = STATIC_ROOTS.find((root) => root.name === "operator");
    const controller = await readFile(new URL("app.js", operator.url), "utf8");
    const runLoader = sourceBetween(
      controller,
      "async function loadRuns(",
      "function selectRun(",
    );
    const sessionLoader = sourceBetween(
      controller,
      "async function loadSessions(",
      "function selectSession(",
    );

    assert.match(controller, /mergeCatalogRefresh,/);
    assert.match(
      runLoader,
      /refresh\s*\? mergeCatalogRefresh\(incoming, state\.archive\.runs, runId, MAX_CATALOG_ITEMS\)/,
    );
    assert.match(
      sessionLoader,
      /refresh\s*\? mergeCatalogRefresh\(incoming, state\.archive\.sessions, sessionId, MAX_CATALOG_ITEMS\)/,
    );
    assert.match(
      runLoader,
      /append \? state\.archive\.runs : incoming,[\s\S]*append \? incoming : \[\]/,
    );
    assert.match(
      sessionLoader,
      /append \? state\.archive\.sessions : incoming,[\s\S]*append \? incoming : \[\]/,
    );
    assert.doesNotMatch(runLoader, /mergeUniquePage\(/);
    assert.doesNotMatch(sessionLoader, /mergeUniquePage\(/);
    assert.match(runLoader, /const authority = append[\s\S]*runCatalogAuthority \+ 1/);
    assert.match(
      runLoader,
      /authority === state\.archive\.runCatalogAuthority/,
    );
    assert.match(
      sessionLoader,
      /const authority = append[\s\S]*sessionCatalogAuthority \+ 1/,
    );
    assert.match(
      sessionLoader,
      /authority === state\.archive\.sessionCatalogAuthority/,
    );
    assert.match(runLoader, /state\.archive\.selectedRun = state\.archive\.runs\.find\(/);
    assert.match(
      sessionLoader,
      /state\.archive\.selectedSession = refreshCatalogSelection\(/,
    );
    assert.match(
      runLoader,
      /const replaceCursor = !refresh \|\| state\.archive\.runs\.length === 0/,
    );
    assert.match(
      runLoader,
      /if \(replaceCursor\) state\.archive\.nextRunCursor = cursorValue\(response\)/,
    );
    assert.match(
      sessionLoader,
      /const replaceCursor = !refresh \|\| state\.archive\.sessions\.length === 0/,
    );
    assert.match(
      sessionLoader,
      /if \(replaceCursor\) state\.archive\.nextSessionCursor = cursorValue\(response\)/,
    );
    for (const loader of [runLoader, sessionLoader]) {
      assert.doesNotMatch(loader, /stopStream\(|startObservationStream\(/);
      assert.doesNotMatch(loader, /resetLiveRecords\(|createObservationState\(/);
      assert.doesNotMatch(loader, /archiveCatalogScrollTop\s*=/);
      assert.doesNotMatch(loader, /continuationEligibility\s*=/);
    }
  });

  it("marks only newly polled sessions and drives catalog polling through the tested timer seam", async () => {
    const operator = STATIC_ROOTS.find((root) => root.name === "operator");
    const [controller, styles] = await Promise.all([
      readFile(new URL("app.js", operator.url), "utf8"),
      readFile(new URL("app.css", operator.url), "utf8"),
    ]);
    const poller = sourceBetween(
      controller,
      "const archiveCatalogPoller = createArchiveCatalogPoller(",
      "function stopModelFreshness(",
    );
    const sessionLoader = sourceBetween(
      controller,
      "async function loadSessions(",
      "function selectSession(",
    );
    const selectRun = sourceBetween(
      controller,
      "function selectRun(",
      "async function loadSessions(",
    );
    const selectSession = sourceBetween(
      controller,
      "async function selectSession(",
      "async function loadSelectedSessionObservation(",
    );
    const sessionCatalog = sourceBetween(
      controller,
      "function renderSessionCatalog(",
      "function selectedSessionButton(",
    );

    assert.match(controller, /createArchiveCatalogPoller,/);
    assert.match(controller, /createSessionDiscoveryState,/);
    assert.match(controller, /refreshCatalogSelection,/);
    assert.match(controller, /sessionDiscoveryTransition,/);
    assert.match(
      controller,
      /sessionDiscovery:\s*createSessionDiscoveryState\(\)/,
    );
    assert.doesNotMatch(controller, /archivePollTimer|archivePollInFlight|ARCHIVE_POLL_MS/);
    assert.match(poller, /setTimeoutFn:\s*\(callback, delay\) => window\.setTimeout\(callback, delay\)/);
    assert.match(poller, /clearTimeoutFn:\s*\(timer\) => window\.clearTimeout\(timer\)/);
    assert.match(poller, /getSelectedRun:/);
    assert.match(poller, /loadRuns:\s*\(\) => loadRuns\(\{ refresh: true \}\)/);
    assert.match(poller, /loadSessions\(\{[\s\S]*refresh: true,[\s\S]*polling: true/);
    assert.doesNotMatch(poller, /selectRun\(|selectSession\(/);

    assert.match(selectRun, /type:\s*"select-run"/);
    assert.match(sessionLoader, /polling = false/);
    assert.match(sessionLoader, /type:\s*"sessions-loaded"/);
    assert.match(sessionLoader, /sessionIds:\s*state\.archive\.sessions\.map\(sessionId\)/);
    assert.match(sessionLoader, /polling,/);
    assert.match(
      sessionLoader,
      /state\.archive\.selectedSession = refreshCatalogSelection\([\s\S]*state\.archive\.selectedSession,[\s\S]*state\.archive\.sessions,[\s\S]*sessionId/,
    );
    assert.match(selectSession, /type:\s*"acknowledge"/);
    assert.match(selectSession, /direct:\s*true/);
    assert.ok(
      selectSession.indexOf('type: "acknowledge"')
        < selectSession.indexOf("selectedSessionUnchanged"),
      "an unchanged direct click must still acknowledge the discovery",
    );
    assert.match(sessionCatalog, /const unseenSessionIds = new Set\(/);
    assert.match(sessionCatalog, /unseenSessionIds\.has\(id\)/);
    assert.match(sessionCatalog, /"새 관측"/);
    assert.match(styles, /\.catalog-item\s+\.catalog-badge\s*\{/);
  });

  it("keeps the Operator handoff timeline stable across polling renders", async () => {
    const operator = STATIC_ROOTS.find((root) => root.name === "operator");
    const [markup, controller] = await Promise.all([
      readFile(new URL("index.html", operator.url), "utf8"),
      readFile(new URL("app.js", operator.url), "utf8"),
    ]);
    const timeline = sourceBetween(
      controller,
      "function renderTransitionTimeline(",
      "function renderModelControl(",
    );

    assert.match(
      markup,
      /<ol[^>]*id="handoff-stage-list"[^>]*tabindex="0"[^>]*aria-label="모델 전환 단계 기록"/,
    );
    assert.match(
      markup,
      /<button[^>]*id="handoff-latest"[^>]*type="button"[^>]*aria-controls="handoff-stage-list"/,
    );
    assert.doesNotMatch(
      markup.match(/<div class="handoff-timing"[^>]*>/)?.[0] || "",
      /aria-live/,
    );
    assert.match(controller, /from "\/handoff\.js"/);
    assert.match(timeline, /reconcileKeyedStageRows\(/);
    assert.match(timeline, /captureTimelineAnchor\(/);
    assert.match(timeline, /restoreTimelineAnchor\(/);
    assert.match(timeline, /nextTimelineViewport\(/);
    assert.doesNotMatch(timeline, /handoffTiming\.replaceChildren/);
    assert.doesNotMatch(controller, /MAX_RENDERED_MODEL_STAGES/);
  });

  it("renders factual handoff progress through one accessible status boundary", async () => {
    const operator = STATIC_ROOTS.find((root) => root.name === "operator");
    const [markup, controller, styles] = await Promise.all([
      readFile(new URL("index.html", operator.url), "utf8"),
      readFile(new URL("app.js", operator.url), "utf8"),
      readFile(new URL("app.css", operator.url), "utf8"),
    ]);

    for (const field of [
      "current-stage",
      "current-duration",
      "total-duration",
      "target-availability",
      "freshness",
    ]) {
      assert.match(markup, new RegExp(`data-handoff-field="${field}"`));
    }
    assert.equal(
      [...markup.matchAll(/data-milestone="(archive|stop|start|verify|activate)"/g)].length,
      5,
    );
    assert.equal([...markup.matchAll(/data-milestone-state/g)].length, 5);
    assert.doesNotMatch(markup, /id="handoff-progress"/);
    assert.doesNotMatch(controller, /handoffProgress/);
    const status = markup.match(/<p[^>]*id="handoff-status"[^>]*>/)?.[0] || "";
    assert.match(status, /role="status"/);
    assert.match(status, /aria-live="polite"/);
    assert.match(status, /aria-atomic="true"/);

    for (const helper of [
      "handoffOutcome",
      "handoffPhaseProgress",
      "handoffPollFreshness",
      "handoffStagePresentation",
    ]) {
      assert.match(controller, new RegExp(`${helper}\\(`));
    }
    assert.match(controller, /window\.setInterval\(updateHandoffFreshness,\s*1000\)/);
    assert.doesNotMatch(styles, /@keyframes handoff-progress/);
    assert.doesNotMatch(styles, /animation:\s*handoff-progress/);
    assert.match(styles, /\.handoff-milestones/);
    assert.match(styles, /\.handoff-summary/);
    assert.match(styles, /\.handoff-stage-list li\[data-state="active"\]/);
    assert.match(styles, /\.handoff-stage-list li\[data-context="recovery"\]/);
    for (const label of ["완료", "진행 중", "대기", "실패"]) {
      assert.match(controller, new RegExp(`"${label}"`));
    }
  });

  it("wires Operator authentication probes without adding a DOM controller", async () => {
    const operator = STATIC_ROOTS.find((root) => root.name === "operator");
    const controller = await readFile(new URL("app.js", operator.url), "utf8");

    assert.match(controller, /from "\/auth-probe\.js"/);
    assert.match(controller, /source\.addEventListener\("error",/);
    assert.match(controller, /window\.addEventListener\("pageshow", probeAuthentication\)/);
    assert.match(controller, /window\.addEventListener\("focus", probeAuthentication\)/);
    assert.match(controller, /document\.addEventListener\("visibilitychange",/);
    assert.match(controller, /document\.visibilityState === "visible"/);
  });

  it("guards every Operator session workflow against a stale authentication epoch", async () => {
    const operator = STATIC_ROOTS.find((root) => root.name === "operator");
    const controller = await readFile(new URL("app.js", operator.url), "utf8");
    const guardedFunctions = [
      ["async function loadRuns(", "function selectRun("],
      ["async function loadSessions(", "function selectSession("],
      ["async function loadEvents(", "function resetArchiveAndReload("],
      ["async function hydrateContinuationPrefix(", "async function continueArchivedConversation("],
      ["async function continueArchivedConversation(", "function resetArchiveAndReload("],
      ["async function loadModelControl(", "function openModelDialog("],
      ["async function requestModelSwitch(", "async function loadConsole("],
      ["async function loadConsole(", "async function createConversation("],
      ["async function createConversation(", "function newClientMessageId("],
      ["async function sendCurrentMessage(", "function messageMaxChars("],
    ];

    assert.match(
      controller,
      /createAuthProbe,[\s\S]*createEpochCapture,[\s\S]*createSingleFlight,[\s\S]*from "\/auth-probe\.js"/,
    );
    for (const [start, end] of guardedFunctions) {
      const workflow = sourceBetween(controller, start, end);
      assert.match(workflow, /const authEpochCurrent = captureAuthEpoch\(\);/, start);
      assert.match(workflow, /authEpochCurrent\(\)/, start);
    }

    const login = sourceBetween(
      controller,
      'elements.loginForm.addEventListener("submit", async (event) => {',
      'elements.logout.addEventListener("click", async () => {',
    );
    const logout = sourceBetween(
      controller,
      'elements.logout.addEventListener("click", async () => {',
      'elements.activeMode.addEventListener("click",',
    );
    for (const workflow of [login, logout]) {
      const begin = workflow.indexOf("authSessionMutation.begin()");
      const advance = workflow.indexOf("advanceAuthEpoch();");
      const request = workflow.indexOf("await request(");
      assert.ok(
        begin !== -1 && begin < advance && advance < request,
        "auth mutation serialization and epoch advancement must precede the session request",
      );
      assert.match(workflow, /if \(authMutation === null\) return;/);
      assert.match(workflow, /authSessionMutation\.end\(authMutation\)/);
      assert.match(workflow, /const authEpochCurrent = captureAuthEpoch\(\);/);
      assert.match(workflow, /if \(!authEpochCurrent\(\)\) return;/);
    }
    assert.match(
      sourceBetween(
        controller,
        'elements.copyDetail.addEventListener("click", async () => {',
        'window.addEventListener("pageshow",',
      ),
      /if \(!authEpochCurrent\(\)\) return;/,
    );
  });
});
