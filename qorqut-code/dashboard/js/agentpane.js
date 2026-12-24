// Agent tasks use the drawer's shared task UI.
// Task clicks open the existing drawer detail; project writes stay in tasks.js.
const AGPAD_POLL_MS = 12000; // Shared poll cadence; the Viewbox reads at this interval.
const AGENT_PANE_RATIO_KEY = "agent-pane-ratio";
const AGENT_PANE_DEFAULT_RATIO = 1 / 2.15;
const AGENT_PANE_MIN_CHAT = 260, AGENT_PANE_MIN_OVERVIEW = 240;
let _agpad = null;

// ------------------------------------------------------------ workspace registry
// The pane's views are declared by core's workspace_types read; the built-in
// declaration keeps Focus available when that read is unavailable.
const WORKSPACE_BASE_VIEWS = new Set(["tasks", "globalTasks"]);
const WORKSPACE_SEED = [
  { key: "focus", display_name: "Focus", supported_roles: ["ordubashy", "global-worker"], renderer: "focus_board",
    presentation_actions: [] },
];
// Renderers register themselves (core's Focus below, installed extensions through
// their same-origin assets). A registration only supplies behavior and static
// display metadata; availability still comes from the server's workspace_types.
const WORKSPACE_RENDERERS = new Map();
function registerWorkspaceRenderer(renderer, definition) {
  const fn = value => value === undefined || typeof value === "function";
  if (typeof renderer !== "string" || !/^[a-z][a-z0-9_]{0,63}$/.test(renderer)) throw new Error("Workspace renderer name is malformed.");
  if (WORKSPACE_RENDERERS.has(renderer)) throw new Error(`Workspace renderer ${renderer} is already registered.`);
  if (!definition || typeof definition !== "object" || typeof definition.mount !== "function"
      || !fn(definition.tick) || !fn(definition.dispose)
      || (definition.leading !== undefined && typeof definition.leading !== "boolean")
      || !definition.views || typeof definition.views !== "object" || Array.isArray(definition.views)) {
    throw new Error(`Workspace renderer ${renderer} has a malformed definition.`);
  }
  const views = Object.entries(definition.views);
  for (const [key, view] of views) {
    if (!/^[a-z][a-z0-9_]{0,63}$/.test(key) || !view || typeof view.label !== "string" || !view.label || typeof view.icon !== "string") {
      throw new Error(`Workspace renderer ${renderer} has a malformed view.`);
    }
  }
  WORKSPACE_RENDERERS.set(renderer, { mount: definition.mount, tick: definition.tick, dispose: definition.dispose, leading: !!definition.leading });
  if (typeof T_VIEW_LABEL === "object" && typeof T_VIEW_ICON === "object") {
    for (const [key, view] of views) { T_VIEW_LABEL[key] = view.label; T_VIEW_ICON[key] = view.icon; }
  }
}
window.registerWorkspaceRenderer = registerWorkspaceRenderer;
// Each renderer owns its cache and poll gate.
registerWorkspaceRenderer("focus_board", {
  mount: p => agfocusMount(p), tick: p => agfocusTick(p), leading: true,
  views: { focus: { label: "Focus", icon: typeof T_VIEW_ICON === "object" ? T_VIEW_ICON.focus || "" : "" } },
});

// Installed extensions' UI assets: the owner-only manifest names same-origin files
// beneath /extensions/<id>/assets/, each loaded once. A failure leaves that
// extension's workspace on the ordinary unsupported state.
let extensionLoadPending = null;
const EXTENSION_ASSET = /^\/extensions\/([a-z][a-z0-9_-]{0,63})\/assets\/[A-Za-z0-9._-]+\.(js|css)$/;
function extensionAssets(entry, kind) {
  const ext = kind === "scripts" ? "js" : "css";
  const list = entry.assets && entry.assets[kind];
  if (list === undefined) return [];
  if (!Array.isArray(list)) throw new Error("Extension asset list is malformed.");
  return [...new Set(list)].map(path => {
    const match = typeof path === "string" && !path.includes("..") ? EXTENSION_ASSET.exec(path) : null;
    if (!match || match[1] !== entry.id || match[2] !== ext) throw new Error(`Extension asset ${path} is not allowed.`);
    return path;
  });
}
function extensionAssetAdd(path, kind) {
  return new Promise((resolve, reject) => {
    const node = document.createElement(kind === "scripts" ? "script" : "link");
    if (kind === "scripts") node.src = path; else { node.rel = "stylesheet"; node.href = path; }
    node.onload = () => resolve();
    node.onerror = () => reject(new Error(`Extension asset ${path} did not load.`));
    (document.head || document.body).appendChild(node);
  });
}
function extensionsLoad() {
  if (extensionLoadPending) return extensionLoadPending;
  extensionLoadPending = (async () => {
    const entries = coreData(await api("/root/extensions")).extensions;
    if (!Array.isArray(entries)) return;
    const seen = new Set();
    for (const entry of entries) {
      if (!entry || typeof entry.id !== "string" || seen.has(entry.id)) continue;
      seen.add(entry.id);
      try {
        const scripts = extensionAssets(entry, "scripts"), styles = extensionAssets(entry, "styles");
        await Promise.all(styles.map(path => extensionAssetAdd(path, "styles")));
        for (const path of scripts) await extensionAssetAdd(path, "scripts");
      } catch (_) { /* that extension stays unavailable */ }
    }
  })().catch(() => {});
  return extensionLoadPending;
}
let workspaceDeclaration = null, workspaceDeclarationAsked = false, workspaceDeclarationPending = null;

function normalizeWorkspaceType(value) {
  if (!value || typeof value !== "object" || typeof value.key !== "string" || !value.key
      || value.key === "threads" || value.renderer === "threads") return null;
  const strings = list => Array.isArray(list) ? list.filter(item => typeof item === "string") : [];
  // The lists an extension declares for the record-list renderer: their id, label, icon and record types.
  const lists = Array.isArray(value.lists) ? value.lists.filter(item => item && typeof item === "object"
    && typeof item.id === "string" && typeof item.label === "string" && typeof item.icon === "string"
    && Array.isArray(item.record_types) && item.record_types.every(type => typeof type === "string"))
    .map(item => ({ id: item.id, label: item.label, icon: item.icon, record_types: [...item.record_types] })) : [];
  return { key: value.key, display_name: typeof value.display_name === "string" ? value.display_name : value.key,
    supported_roles: strings(value.supported_roles), renderer: typeof value.renderer === "string" ? value.renderer : "",
    presentation_actions: strings(value.presentation_actions), lists };
}
function workspaceTypes() { return (workspaceDeclaration || WORKSPACE_SEED).filter(type => type.key !== "threads" && type.renderer !== "threads"); }
// A server-declared tab's header label and icon, registered the way a renderer's own static views are: the workspace's
// name, and the icon of its first list (the built-in record-list renderer draws those types).
function workspaceTypeLabels(types) {
  if (typeof T_VIEW_LABEL !== "object" || typeof T_VIEW_ICON !== "object") return;
  for (const type of Array.isArray(types) ? types : []) {
    if (!type || type.renderer !== "record_lists" || !type.key) continue;
    if (type.display_name) T_VIEW_LABEL[type.key] = type.display_name;
    const icon = typeof recordListIcon === "function" && type.lists.length ? recordListIcon(type.lists[0].icon) : "";
    if (icon) T_VIEW_ICON[type.key] = icon;
  }
}
function workspaceType(key) { return workspaceTypes().find(type => type.key === key) || null; }
function workspaceRenderer(type) { return type && WORKSPACE_RENDERERS.get(type.renderer)?.mount || null; }
function workspaceViewsFor(roleId) { return roleId ? workspaceTypes().filter(type => type.supported_roles.includes(roleId)) : []; }
// Anything the pane's base views do not own is a workspace view, mountable only
// through the registry (or shown as an honest unsupported placeholder).
function agpadWorkspaceView(view) { return !WORKSPACE_BASE_VIEWS.has(view); }

// The old Project entry, extension-declared campaign_review type and the removed
// Activity/Inbox overview never add a right-pane tab or restore a stale pane selection; Project keeps its
// stable key so links work. Project data stays reachable through
// Project records and status/inbox delivery through the
// backend the roster reads. The removed Todo board (attentionBoard) is retired the same way: a remembered or
// linked selection opens Focus, where task links now open and the owner keeps todos as "-" lines in the notes.
const AGPAD_RETIRED_PANE_VIEWS = new Set(["project", "campaign_review", "status", "inbox", "activity", "attentionBoard"]);
// Browser appears for any agent with a configured browser binding; the full
// Desktop remains Ordubashy's alone (core also enforces this on the binding).
// Viewbox is offered to registered agents except Learning Applier (the owner-only board is keyed by agent id).
function agentPaneViewAllowed(roleId, view) {
  // The Context graph is for Ordubashy and the Learning Applier in every mode.
  if (view === "context_graph") return roleId === "ordubashy" || roleId === "learning-applier";
  // Testing mode only: Timeline, Journal, Files and Expert agents.
  if (view === "files" || view === "timeline" || view === "journal" || view === "expert_agents") return roleId === "ordubashy" && typeof testingModeEnabled === "function" && testingModeEnabled();
  if (view === "explorer" || view === "work") return roleId === "ordubashy";
  // Calendar only while a calendar is known to be connected (js/global-calendar.js); unknown or none hides it.
  if (view === "calendar" && !(typeof calendarConnection === "object" && calendarConnection.connected())) return false;
  return view !== "threads" && !(view === "journal" && roleId !== "ordubashy") && !AGPAD_RETIRED_PANE_VIEWS.has(view)
    && !(view === "viewbox" && roleId === "learning-applier");
}
function agentPaneViews(scope, roleId, base = [], browser = false, agentId = null) {
  const leading = [], trailing = [];
  for (const type of workspaceViewsFor(roleId)) (WORKSPACE_RENDERERS.get(type.renderer)?.leading ? leading : trailing).push(type.key);
  const personal = typeof agentWorkspaceViews === 'function' ? agentWorkspaceViews(scope, roleId) : [];
  leading.unshift(...personal.filter(view => !['journal', 'calendar', 'context_graph'].includes(view)));
  // Ordubashy has one Browser entry whose Browser/Desktop mode is chosen in the viewer.
  if (roleId === "ordubashy") leading.push("timeline");
  if (roleId === "learning-applier") leading.push("changes");
  if (browser || roleId === "ordubashy") leading.push("browser");
  if (roleId === "ordubashy") leading.push("desktop");
  return [...new Set([...leading, ...base, ...personal.filter(view => ['calendar', 'context_graph', 'journal'].includes(view)), ...(roleId === "ordubashy" ? ["work", "explorer", "files", "expert_agents"] : []), ...(agentId ? ["viewbox"] : []), ...trailing])]
    .filter(view => agentPaneViewAllowed(roleId, view));
}
// The agent workspace app's compact header keeps Viewbox beside Focus; an embedded page has no header to arrange.
function agpadPaneApp(p) { return !!document.body?.classList?.contains("agent-workspace-app"); }
// The header shows one Browser entry for Ordubashy's Browser and Desktop modes.
// For any agent with the Focus workspace, Browser, Desktop, Calendar and Viewbox are details of its Focus: the Focus strip opens them, so they have no header entries.
const AGPAD_FOCUS_SURFACES = new Set(["browser", "desktop", "calendar", "viewbox"]);
function agpadFocusSurfaces(p) { return !!p.agentId && p.views.includes("focus"); }
function agpadHeadViews(p) {
  const views = (agpadFocusSurfaces(p) ? p.views.filter(view => !AGPAD_FOCUS_SURFACES.has(view))
    : p.workspaceRole === "ordubashy" ? p.views.filter(view => view !== "desktop") : p.views)
    .filter(view => agentPaneViewAllowed(p.workspaceRole, view));
  if (!agpadPaneApp(p)) return views;
  const header = [...views];
  if (header.includes("focus") && header.includes("viewbox")) {
    header.splice(header.indexOf("viewbox"), 1);
    header.splice(header.indexOf('focus') + 1, 0, "viewbox");
  }
  return header;
}
function agpadHeadActive(p, view) {
  if (agpadFocusSurfaces(p) && AGPAD_FOCUS_SURFACES.has(view)) return "focus";
  return view === "desktop" && p.workspaceRole === "ordubashy" ? "browser" : view;
}
function agpadModeKey(p) { return p.agentId ? `agpad:mode:${p.agentId}` : null; }
// Selecting the Browser entry reopens the mode the owner last used for this agent.
function agpadTabView(p, view) {
  if (view !== "browser" || p.workspaceRole !== "ordubashy" || !p.views.includes("desktop")) return view;
  const key = agpadModeKey(p);
  return (p.browserMode || (key && ls(key))) === "desktop" ? "desktop" : "browser";
}
function agpadBrowserTab(p) { return typeof agbrowserTab === "function" && agbrowserTab(p); }

function workspaceTypesLoad() {
  if (workspaceDeclarationAsked) return workspaceDeclarationPending;
  workspaceDeclarationAsked = true;
  // One best-effort read per page load; the built-in declaration is the fallback.
  // Extension assets load first so their renderers exist when the declared types appear.
  workspaceDeclarationPending = extensionsLoad().then(() => post("/root/operations/workspace_types", {})).then(result => {
    const types = coreData(result)?.types;
    if (Array.isArray(types)) workspaceDeclaration = types.map(normalizeWorkspaceType).filter(Boolean);
    workspaceTypeLabels(workspaceDeclaration || []);
    return workspaceDeclaration;
  }).catch(() => workspaceDeclaration).finally(() => {
    workspaceDeclarationPending = null;
    if (_agpad) agpadWorkspaceViewsSync(_agpad);
  });
  return workspaceDeclarationPending;
}

function agpadWorkspaceViewsSync(p) {
  if (!p.workspaceRole) return;
  const views = agentPaneViews(p.workspaceScope, p.workspaceRole, p.workspaceBase, agpadBrowserTab(p), p.agentId);
  if (views.join("\u0000") === p.views.join("\u0000")) return;
  const before = agpadHeadViews(p).join("\u0000");
  p.views = views;
  // A nested Browser/Desktop/Viewbox surface survives view changes that leave the Focus header as it was.
  if (agpadFocusSurfaces(p) && p.view === "focus" && before === agpadHeadViews(p).join("\u0000")) return;
  agpadSetView(p, views.includes(p.view) ? p.view : views[0]);
}

// Testing-only tabs follow changes from Settings and other browser tabs. If a
// selected view becomes unavailable, the normal transition also disposes it.
if (typeof testingModeSubscribe === 'function') testingModeSubscribe(() => {
  if (_agpad?.workspaceRole === 'ordubashy') agpadWorkspaceViewsSync(_agpad);
});
// The Calendar view and its Focus launcher follow whether a calendar is connected. global-calendar.js loads after this file,
// so the first registered agent pane starts the watch and the one start-up check.
let agpadCalendarWatched = false;
function agpadCalendarWatch() {
  if (agpadCalendarWatched || typeof calendarConnection !== "object") return;
  agpadCalendarWatched = true;
  calendarConnection.subscribe(() => {
    const p = _agpad;
    if (!p) return;
    // Where Focus holds the Calendar launcher only the view list changes; the open view is never re-mounted for it.
    if (agpadFocusSurfaces(p) && p.view !== "calendar") p.views = agentPaneViews(p.workspaceScope, p.workspaceRole, p.workspaceBase, agpadBrowserTab(p), p.agentId);
    else agpadWorkspaceViewsSync(p);
    p.focusSurfaces?.paint?.();
  });
  void calendarConnection.check();
}

function agpadWorkspaceMount(p, view) {
  if (!agentPaneViewAllowed(p.workspaceRole, view)) return;
  if (view === "files") { agentFilesMount(p); return; }
  if (view === "work") { agentWorkMount(p); return; }
  if (view === "explorer") { agentExplorerMount(p); return; }
  if (view === "expert_agents") { expertAgentsMount(p); return; }
  if (view === "timeline" && p.workspaceRole === "ordubashy") { agentTimelineMount(p); return; }
  if (view === "changes" && p.workspaceRole === "learning-applier") { overseerMount(p); return; }
  if (typeof agentWorkspaceMount === 'function' && agentWorkspaceMount(p, view)) return;
  if (view === "desktop" && p.workspaceRole === "ordubashy") { agfocusDesktopMount(p); return; }
  if (view === "browser" && typeof agbrowserMount === "function") { agbrowserMount(p); return; }
  if (view === "viewbox" && typeof agviewboxMount === "function") { agviewboxMount(p); return; }
  const type = workspaceType(view);
  if (type && p.workspaceRole && !type.supported_roles.includes(p.workspaceRole)) { workspaceUnsupportedMount(p, type); return; }
  const mount = workspaceRenderer(type);
  if (mount) { mount(p); return; }
  workspaceUnsupportedMount(p, type);
}

function workspaceUnsupportedMount(p, type) {
  const body = $("#agpad-body", p.el);
  if (!body) return;
  const key = type ? type.key : p.view;
  const reason = !type ? `No workspace type named “${key}” is installed.`
    : p.workspaceRole && !type.supported_roles.includes(p.workspaceRole) ? `${type.display_name} is not available to this agent's role.`
    : !workspaceRenderer(type) ? `This dashboard has no renderer for ${type.display_name}${type.renderer ? ` (${type.renderer})` : ""}.`
    : `${type.display_name} cannot be shown here.`;
  body.innerHTML = `<section class="agpad-unsupported" role="status"><div class="global-eyebrow">Workspace</div>
    <h2>Unsupported workspace</h2><p>${esc(reason)}</p><p class="muted">Nothing is shown for “${esc(key)}” instead of an empty pane.</p>
    <button type="button" class="quiet" data-workspace-back>Back to ${esc(workspaceBaseLabel(p))}</button></section>`;
  const back = $("[data-workspace-back]", body);
  const first = p.views.find(view => WORKSPACE_BASE_VIEWS.has(view)) || p.views[0];
  if (back) back.onclick = () => agpadSetView(p, first);
}

function workspaceBaseLabel(p) {
  return T_VIEW_LABEL[p.views.find(view => WORKSPACE_BASE_VIEWS.has(view)) || p.views[0]] || "the pane";
}

// ?workspace=<key> opens that view once, the way ?focus_item opens a card today.
function agTakeLinkedWorkspace(hash) {
  if (hash && location.hash && location.hash !== hash) return null;
  const requested = new URLSearchParams(location.search || "").get("workspace");
  if (!requested) return null;
  const url = new URL(location.href);
  url.searchParams.delete("workspace");
  history.replaceState(null, "", url);
  return requested;
}

// A linked view must already be one of the pane's views or an installed workspace type. While the workspace
// declaration is still loading, an unrecognized key waits on that read (the default view stays usable) and is
// honored only if it turns out to be installed and the owner has not moved elsewhere. Anything else is ignored.
function agpadRequestView(p, view) {
  // Built-in views keep their camelCase keys (attentionBoard was one); registered workspace types are lowercase.
  if (typeof view !== "string" || !(p.views.includes(view) || /^[a-z][a-z0-9_]{0,63}$/.test(view))) return false;
  // A Calendar link that arrives before the start-up check has answered waits for it (the default view stays usable), and is
  // honored only if a calendar turns out to be connected and the owner has not moved elsewhere.
  if (view === "calendar" && typeof calendarConnection === "object" && calendarConnection.state === "unknown") {
    if (!p.viewShown) agpadSetView(p, p.views[0]);
    const pending = p.pendingView = {view};
    return calendarConnection.check().then(() => {
      if (p.pendingView !== pending) return false;
      p.pendingView = null;
      return _agpad === p && calendarConnection.connected() ? agpadRequestView(p, view) : false;
    });
  }
  if (!agentPaneViewAllowed(p.workspaceRole, view)) return false;
  // Tables lives in the shared drawer: the retired key never adds a tab (links translate first).
  if (view === "tables") return false;
  if (!p.views.includes(view) && !workspaceType(view)) {
    const loading = p.workspaceRole ? workspaceTypesLoad() : null;
    if (!loading) return false;
    if (!p.viewShown) agpadSetView(p, p.views[0]);
    const pending = p.pendingView = {view};
    return loading.then(() => {
      if (p.pendingView !== pending) return false;
      p.pendingView = null;
      if (_agpad === p && workspaceType(view)) return agpadRequestView(p, view);
      return false;
    });
  }
  if (!p.views.includes(view)) p.views.push(view);
  const result = agpadSetView(p, view);
  const succeeded = () => _agpad === p && agpadShownView(p) === view;
  return result?.then ? result.then(succeeded) : succeeded();
}

function agpadWorkspaceTick(p) {
  if ((p.view === "viewbox" || p.surface?.kind === "viewbox") && typeof agviewboxTick === "function") agviewboxTick(p);
  for (const view of p.views) {
    const type = workspaceType(view);
    const tick = type && WORKSPACE_RENDERERS.get(type.renderer)?.tick;
    if (typeof tick === "function") tick(p);
  }
}

function agentPaneDividerMount(root) {
  const divider = root?.querySelector?.("[data-agent-pane-divider]");
  const chat = root?.querySelector?.(".chat.agentchat");
  const terminal = root?.querySelector?.(".global-agent-session") || chat;
  const pane = root?.querySelector?.(".agpad");
  if (!root || !divider || !chat || !terminal || !pane || !root.style) return () => {};

  let ratio = Number(ls(AGENT_PANE_RATIO_KEY));
  if (!Number.isFinite(ratio) || ratio <= 0 || ratio >= 1) ratio = AGENT_PANE_DEFAULT_RATIO;
  let preferredRatio = ratio, shield = null, dragging = false;
  const resize = typeof ResizeObserver === "function" ? new ResizeObserver(() => {
    if (!dragging) apply(preferredRatio);
  }) : null;
  const span = () => {
    const c = terminal.getBoundingClientRect(), p = pane.getBoundingClientRect();
    return { start: c.left, width: Math.max(0, c.width + p.width), divider: divider.getBoundingClientRect() };
  };
  const bounds = () => {
    const width = span().width;
    if (!width) return [0, 1];
    const low = AGENT_PANE_MIN_CHAT / width;
    const high = 1 - AGENT_PANE_MIN_OVERVIEW / width;
    return low <= high ? [low, high] : [.5, .5];
  };
  const apply = (next, save = false) => {
    const [low, high] = bounds();
    ratio = Math.min(high, Math.max(low, Number(next) || AGENT_PANE_DEFAULT_RATIO));
    root.style.setProperty("--ag-chat-fr", `${ratio}fr`);
    root.style.setProperty("--ag-pane-fr", `${1 - ratio}fr`);
    divider.setAttribute("aria-valuemin", String(Math.round(low * 100)));
    divider.setAttribute("aria-valuemax", String(Math.round(high * 100)));
    divider.setAttribute("aria-valuenow", String(Math.round(ratio * 100)));
    if (save) { preferredRatio = ratio; ls(AGENT_PANE_RATIO_KEY, String(ratio)); }
    return ratio;
  };
  apply(ratio);

  const finish = () => {
    if (!dragging) return;
    dragging = false;
    divider.classList.remove("dragging");
    root.classList.remove("agent-pane-dragging");
    shield?.remove(); shield = null;
    preferredRatio = ratio;
    ls(AGENT_PANE_RATIO_KEY, String(ratio));
  };
  const move = event => {
    if (!dragging) return;
    const { start, width, divider: d } = span();
    if (width) apply((event.clientX - start - d.width / 2) / width);
  };
  const begin = event => {
    if (event.button !== 0) return;
    event.preventDefault();
    dragging = true;
    divider.classList.add("dragging");
    root.classList.add("agent-pane-dragging");
    shield = document.createElement("div");
    shield.className = "agent-pane-drag-shield";
    shield.addEventListener("pointermove", move);
    shield.addEventListener("pointerup", finish, { once: true });
    shield.addEventListener("pointercancel", finish, { once: true });
    document.body.appendChild(shield);
    divider.setPointerCapture?.(event.pointerId);
    window.addEventListener("blur", finish);
  };
  const key = event => {
    const step = .03;
    let next;
    if (event.key === "ArrowLeft") next = ratio - step;
    else if (event.key === "ArrowRight") next = ratio + step;
    else if (event.key === "Home") next = bounds()[0];
    else if (event.key === "End") next = bounds()[1];
    else return;
    event.preventDefault();
    apply(next, true);
  };
  divider.addEventListener("pointerdown", begin);
  divider.addEventListener("pointermove", move);
  divider.addEventListener("pointerup", finish);
  divider.addEventListener("pointercancel", finish);
  divider.addEventListener("keydown", key);
  root._agentPaneDividerRefresh = () => apply(preferredRatio);
  resize?.observe(root);
  return () => {
    finish();
    resize?.disconnect();
    window.removeEventListener("blur", finish);
    divider.removeEventListener("pointerdown", begin);
    divider.removeEventListener("pointermove", move);
    divider.removeEventListener("pointerup", finish);
    divider.removeEventListener("pointercancel", finish);
    divider.removeEventListener("keydown", key);
    if (root._agentPaneDividerRefresh) delete root._agentPaneDividerRefresh;
  };
}

// The views whose record reader can show a thread in the Chat area beside the pane: leaving one hands that area back.
const agpadPairedView = p => p?.view === 'focus' || p?.view === 'explorer' || p?.view === 'work';
function agpadDispose() {
  if (_agpad) agpadSurfaceDispose(_agpad);
  _agpad?.focusDetail?.dispose?.();
  if (_agpad?.workspaceFrame && typeof agentWorkspacePairedDetach === 'function') agentWorkspacePairedDetach(_agpad.workspaceFrame.contentWindow);
  else if (agpadPairedView(_agpad) && typeof agentWorkspacePairedRecord === 'function') agentWorkspacePairedRecord(window, null, null);
  _agpad?.workspaceDispose?.();
  for (const renderer of WORKSPACE_RENDERERS.values()) if (_agpad && renderer.dispose) renderer.dispose(_agpad);
  _agpad?.dividerDispose?.();
  _agpad = null;
}

function agpadGroups(tasks, name) {
  const actor = `agent:${name}`;
  const created = t => t.created_by ? t.created_by_kind === 'agent' && String(t.created_by_name || '').toLowerCase() === name.toLowerCase() : t.notes?.[0]?.by === actor;
  const unfinished = tasks.filter(t => !tClosed(t));
  const open = unfinished.filter(t => !taskSnoozed(t));
  const owned = open.filter(t => tAssignees(t).includes(actor));
  return {
    open: owned,
    // Lists carry creator attribution without downloading the entire note history.
    // Retain the first-note proxy only for older payloads without a creator ID.
    waiting: open.filter(t => !tAssignees(t).includes(actor) && created(t)),
    snoozed: unfinished.filter(t => taskSnoozed(t) && (tAssignees(t).includes(actor) || created(t))),
  };
}

// Completed reads may retain data while hidden; starting a poll still requires
// the default visible check and the exact same mounted agent pane.
function agpadActive(p, allowHidden = false) {
  return p && _agpad === p && p.agent && p.open && (allowHidden || !document.hidden) &&
    p.isCurrent() &&
    p.el.isConnected && $("#agpad") === p.el;
}

function agpadMount(name, el, options = {}) {
  if (_agpad) agpadSurfaceDispose(_agpad);
  _agpad?.focusDetail?.dispose?.();
  if (_agpad?.workspaceFrame && typeof agentWorkspacePairedDetach === 'function') agentWorkspacePairedDetach(_agpad.workspaceFrame.contentWindow);
  else if (agpadPairedView(_agpad) && typeof agentWorkspacePairedRecord === 'function') agentWorkspacePairedRecord(window, null, null);
  _agpad?.workspaceDispose?.();
  _agpad?.dividerDispose?.();
  if (_agpad) _agpad.focusDetail = null;
  const workspaceScope = options.workspaceScope || (state.scope === "global" ? "global" : "project");
  const workspaceBase = options.views || [];
  const p = _agpad = {
    project: state.project, agent: name, el, open: !!name && ls(`agpad:${state.project}`) !== "off",
    view: "",
    tasks: null, source: state.tasks, tasksStarted: false, taskError: false, bodyHtml: null,
    views: [], ...options,
    workspaceScope, workspaceBase, workspaceRole: options.workspaceRole || null,
  };
  p.open = !!name; // The pane stays available without a hide/show control.
  // Links to the retired Marketing "desktop" tab land in the agent's Browser view.
  let initialView = options.initialView || (typeof agentWorkspaceDefault === 'function' && agentWorkspaceDefault(p)) || agpadRememberedView(p);
  if (initialView === "desktop" && p.workspaceRole !== "ordubashy" && workspaceScope === "global") initialView = "browser";
  if (initialView === "browser") p.browserRequested = true;
  p.views = agentPaneViews(workspaceScope, p.workspaceRole, workspaceBase, agpadBrowserTab(p), p.agentId);
  if (p.agentId) agpadCalendarWatch();
  if (p.workspaceRole) workspaceTypesLoad();
  if (typeof agbrowserDiscover === "function") agbrowserDiscover(p);
  p.dividerDispose = agentPaneDividerMount(el.closest?.(".agsplit"));
  agpadVisibility(p);
  if (!name) { el.innerHTML = ""; return; }
  el.onclick = e => {
    const row = e.target.closest(".trow");
    // Focus rows reuse the row look, but they are not tasks: their clicks open their own details.
    if (row && !row.closest(".agfocus") && agpadActive(p)) tOpenTask(row.dataset.id);
  };
  // A linked view is honored only when it is a usable key; anything else leaves
  // the pane on its normal first view instead of an empty pane.
  if (!initialView || !agpadRequestView(p, initialView)) agpadSetView(p, p.views[0]);
}

// Browser/Desktop is remembered per registered agent, never shared between agents.
const AGPAD_REMEMBERED_VIEWS = new Set(["browser", "desktop"]);
function agpadViewKey(p) { return p.agentId ? `agpad:view:${p.agentId}` : null; }
function agpadRememberedView(p) {
  const key = agpadViewKey(p), view = key && ls(key);
  return AGPAD_REMEMBERED_VIEWS.has(view) ? view : null;
}
function agpadRememberView(p, view) {
  const key = agpadViewKey(p);
  if (key) ls(key, AGPAD_REMEMBERED_VIEWS.has(view) ? view : "");
}

// One transition for tab content and the nested Focus surfaces; never delay interaction.
function agpadAnimateContent(host) {
  if (!host?.animate || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  host.getAnimations().forEach(animation => animation.cancel());
  host.animate([{opacity:0, transform:'translateY(5px)'}, {opacity:1, transform:'none'}],
    {duration:180, easing:'cubic-bezier(.2,.8,.2,1)'});
}

function agpadSetView(p, view, leaveChecked = false) {
  if (_agpad !== p || !p.views.includes(view) || !agentPaneViewAllowed(p.workspaceRole, view)) return;
  if (agpadFocusSurfaces(p)) {
    // Browser, Desktop and Viewbox items open inside the mounted Focus shell; Focus itself closes them.
    if (AGPAD_FOCUS_SURFACES.has(view)) return agpadSurfaceRequest(p, view, leaveChecked);
    if (view === "focus" && p.view === "focus" && p.surface) return agpadSurfaceClose(p);
  }
  if (!leaveChecked && (p.workspaceFrame || p.journalMount || p.surface?.beforeLeave || p.focusWorkspace?.isOpen?.() || p.explorerWorkspace?.isOpen?.() || p.workWorkspace?.isOpen?.()
      || (agpadPairedView(p) && typeof agentWorkspacePairedBusy === 'function' && agentWorkspacePairedBusy())) && typeof agentWorkspaceCanLeave === 'function') {
    // Resume only against the exact screen the guard inspected: a replaced frame or Journal mount was
    // never checked for unsaved edits, so its own guard has to run instead of this one's result.
    const frame = p.workspaceFrame, journal = p.journalMount, surface = p.surface, priorView = p.view;
    return agentWorkspaceCanLeave(p).then(ok => {
      if (ok && _agpad === p && p.workspaceFrame === frame && p.journalMount === journal && p.surface === surface && p.view === priorView) return agpadSetView(p, view, true);
    });
  }
  if (p.workspaceFrame && typeof agentWorkspacePairedDetach === 'function') agentWorkspacePairedDetach(p.workspaceFrame.contentWindow);
  else if (agpadPairedView(p) && typeof agentWorkspacePairedRecord === 'function') agentWorkspacePairedRecord(window, null, null);
  if (p.view === 'focus' && view !== p.view) p.focusScroll = $('.agfocus-layout', p.el)?.scrollTop || 0;
  agpadSurfaceDispose(p);
  p.focusDetail?.dispose?.();
  p.focusDetail = null;
  p.workspaceDispose?.();
  p.workspaceDispose = null;
  const from = p.view;
  if (from === "desktop") p.desktopRequest = (p.desktopRequest || 0) + 1;
  if (from === "browser") p.browserRequest = (p.browserRequest || 0) + 1;
  if (view !== from) p.pendingView = null;
  p.view = view; p.viewShown = true;
  if (typeof agentWorkspaceViewChanged === 'function') agentWorkspaceViewChanged(p);
  if (view === "browser" || view === "desktop") {
    p.browserMode = view;
    const modeKey = agpadModeKey(p);
    if (modeKey) ls(modeKey, view);
  }
  agpadRememberView(p, view);
  p.bodyHtml = null;
  p.el.innerHTML = tHead({ view: agpadHeadActive(p, view), views: agpadHeadViews(p), bodyId: "agpad-body", taskTools: false });
  tWireHead(p.el, agpadHeadActive(p, from), next => {
    const view = agpadTabView(p, next);
    if (view !== p.view || (view === "focus" && p.surface)) agpadSetView(p, view);
  });
  // The selected Focus entry still closes a nested surface and returns to the Focus items.
  const focusTab = agpadFocusSurfaces(p) ? $('.ttab[data-v="focus"]', p.el) : null;
  if (focusTab) focusTab.onclick = () => { if (p.view !== "focus" || p.surface) agpadSetView(p, "focus"); };
  // Workspace views (Focus, any discovered type) are mounted by
  // their own renderer; an undeclared view gets the honest placeholder.
  if (agpadWorkspaceView(view)) agpadWorkspaceMount(p, view);
  if (view === 'globalTasks') globalTasksMount($('#agpad-body', p.el), {agentId: p.agentId, compact: true});
  agpadPaint(p);
  if (view !== from) agpadAnimateContent($('#agpad-body', p.el));
  agpadTick();
}

// ------------------------------------------------------------ Focus nested surfaces
// For panes with Focus, Browser, Desktop and a Viewbox item render inside the mounted Focus shell, in place of the items list.
// The surface has its own mount context, so closing or switching it never touches the Focus workspace's own teardown.
function agpadShownView(p) { return p.surface ? p.surface.kind : p.view; }

function agpadSurfaceRequest(p, kind, leaveChecked) {
  if (!AGPAD_FOCUS_SURFACES.has(kind) || !p.views.includes(kind) || !agentPaneViewAllowed(p.workspaceRole, kind)) return;
  const open = () => { if (_agpad === p && p.view === "focus" && p.focusMount?.isConnected) return agpadSurfaceOpen(p, kind); };
  if (p.view === "focus" && p.focusMount?.isConnected) return open();
  const moved = agpadSetView(p, "focus", leaveChecked);
  if (moved?.then) return moved.then(open);
  open();
}

// The expanded item's title beside its pill Close. Each mode is opened and closed from the persistent launcher row.
const AGPAD_SURFACE_TITLE = {browser: "Browser", desktop: "Desktop", calendar: "Calendar", viewbox: "Viewbox"};
async function agpadSurfaceOpen(p, kind) {
  return agpadSurfaceTransition(p, () => agpadSurfaceOpenNow(p, kind));
}
async function agpadSurfaceOpenNow(p, kind) {
  if (!AGPAD_FOCUS_SURFACES.has(kind) || !p.views.includes(kind) || !agentPaneViewAllowed(p.workspaceRole, kind)) return;
  const board = p.focusMount, host = board?.querySelector(":scope > .agfocus-surface");
  if (!host || (kind === "desktop" && p.workspaceRole !== "ordubashy")) return;
  const transition = p.surfaceTransition = (p.surfaceTransition || 0) + 1;
  if (!await agpadFocusCanLeave(p) || p.surfaceTransition !== transition || _agpad !== p || p.focusMount !== board || p.view !== 'focus') return;
  p.focusDetail?.back?.();
  const layout = board.querySelector(".agfocus-layout"), switching = !!p.surface;
  if (!switching) p.surfaceScroll = layout?.scrollTop || 0;
  agpadSurfaceDispose(p);
  const body = $(".agfocus-surface-body", host), surface = {kind, dead: false, cleanups: []};
  surface.ctx = {kind, host: body, minHeight: 240,
    current: () => !surface.dead && p.surface === surface && p.view === "focus" && agpadActive(p) && body.isConnected,
    onDispose: fn => surface.cleanups.push(fn),
    reset: () => surface.cleanups.splice(0).reverse().forEach(fn => fn())};
  p.surface = surface;
  board.classList.add("agfocus-surface-open");
  const title = AGPAD_SURFACE_TITLE[kind] || "";
  host.hidden = false;
  host.setAttribute("aria-label", title);
  $(".agfocus-surface-title", host).textContent = title;
  p.pendingView = null;
  if (kind === "browser" || kind === "desktop") {
    p.browserMode = kind;
    const modeKey = agpadModeKey(p);
    if (modeKey) ls(modeKey, kind);
  }
  agpadRememberView(p, kind);
  if (kind === "desktop") agfocusDesktopMount(p, surface.ctx);
  else if (kind === "browser" && typeof agbrowserMount === "function") agbrowserMount(p, false, surface.ctx);
  else if (kind === "viewbox" && typeof agviewboxMount === "function") agviewboxMount(p, surface.ctx);
  else if (kind === "calendar" && typeof calendarMount === "function") {
    // The Calendar page, mounted natively like its old tab; its disposer stops its polling and listeners when the surface goes.
    const page = document.createElement("div");
    page.className = "agent-calendar-host";
    body.classList.add("agfocus-calendar-body");
    body.replaceChildren(page);
    surface.cleanups.push(calendarMount(page, {embedded: true, isCurrent: surface.ctx.current}));
  }
  agpadSurfacePaint(p);
  agpadAnimateContent(body);
  if (!switching) $("[data-surface-close]", host)?.focus({preventScroll: true});
}

// Everything the surface owns (frames, observers, listeners, requests) is released here; Focus's own DOM and state stay.
function agpadSurfaceDispose(p) {
  const surface = p.surface;
  if (!surface) return;
  p.surface = null;
  surface.dead = true;
  for (const fn of surface.cleanups.splice(0).reverse()) { try { fn(); } catch (_) { /* a failed cleanup must not keep the rest alive */ } }
  surface.ctx.host.replaceChildren();
  surface.ctx.host.className = "agfocus-surface-body";
}

async function agpadSurfaceClose(p) {
  return agpadSurfaceTransition(p, () => agpadSurfaceCloseNow(p));
}
async function agpadSurfaceCloseNow(p) {
  const surface = p.surface, board = p.focusMount;
  if (!surface) return;
  const transition = p.surfaceTransition = (p.surfaceTransition || 0) + 1;
  if (surface.beforeLeave && (!await agpadSurfaceBeforeLeave(surface) || p.surfaceTransition !== transition || p.surface !== surface || _agpad !== p)) return false;
  agpadSurfaceDispose(p);
  agpadRememberView(p, "focus");
  agpadSurfacePaint(p);
  if (!board) return;
  board.classList.remove("agfocus-surface-open");
  $(":scope > .agfocus-surface", board).hidden = true;
  const layout = board.querySelector(".agfocus-layout");
  if (layout) layout.scrollTop = p.surfaceScroll || 0;
  agfocusPaint(p);
  agpadAnimateContent(layout);
  const opener = surface.opener?.isConnected ? surface.opener : p.focusSurfaces?.chip(surface.kind) || $('.ttab[data-v="focus"]', p.el);
  opener?.focus({preventScroll: true});
  return true;
}

// The first request owns a pending leave prompt. Repeated clicks share its
// result and cannot invalidate an already accepted discard.
function agpadSurfaceTransition(p, action) {
  if (p.surfaceTransitionPending) return p.surfaceTransitionPending;
  const pending = Promise.resolve().then(action);
  p.surfaceTransitionPending = pending;
  pending.finally(() => { if (p.surfaceTransitionPending === pending) p.surfaceTransitionPending = null; }).catch(() => {});
  return pending;
}
function agpadSurfaceBeforeLeave(surface) {
  if (!surface.beforeLeave) return Promise.resolve(true);
  if (surface.leavePending) return surface.leavePending;
  const pending = Promise.resolve().then(() => surface.beforeLeave());
  surface.leavePending = pending;
  pending.finally(() => { if (surface.leavePending === pending) surface.leavePending = null; }).catch(() => {});
  return pending;
}

// Displacement uses the record workspace's own guard, and only continues against
// the exact surface and workspace that were checked.
async function agpadFocusCanLeave(p) {
  if (!p) return true;
  const surface = p.surface, workspace = p.focusWorkspace;
  if (surface?.beforeLeave && !await agpadSurfaceBeforeLeave(surface)) return false;
  if (_agpad !== p || p.surface !== surface || p.focusWorkspace !== workspace) return false;
  if (workspace?.isOpen?.()) {
    await workspace.close();
    if (_agpad !== p || p.surface !== surface || p.focusWorkspace !== workspace || workspace.isOpen?.()) return false;
  }
  return true;
}

function agpadSurfacePaint(p) {
  p.focusSurfaces?.setActive(p.surface ? p.surface.kind : null, p.surface?.kind === "viewbox" ? p.vb?.selected?.id : null);
}

let focusExpansionGeneration = 0;
window.focusExpansion = {
  async open(spec) {
    if (!spec || typeof spec.mount !== 'function') return null;
    // A child document cannot transfer DOM ownership or mount closures through
    // its own teardown; features forward canonical data to a parent entry point.
    if (typeof embeddedAgentPane !== 'undefined' && embeddedAgentPane) return null;
    if (_agpad?.surfaceTransitionPending && _agpad.surface?.beforeLeave) {
      await _agpad.surfaceTransitionPending;
      return null;
    }
    const generation = ++focusExpansionGeneration, opener = document.activeElement;
    const live = () => generation === focusExpansionGeneration;
    let pane = _agpad;
    const eligible = p => p && p.agentId && agpadActive(p, true) && agpadFocusSurfaces(p);
    if (!eligible(pane) || (spec.agentId != null && String(pane.agentId) !== String(spec.agentId))) {
      const oldPane = pane, oldView = pane?.view, oldSurface = pane?.surface, oldScope = state.scope, oldTab = state.globalTab;
      const profiles = await loadGlobalAgentProfiles().catch(() => []);
      if (!live() || _agpad !== oldPane || oldPane?.view !== oldView || oldPane?.surface !== oldSurface || state.scope !== oldScope || state.globalTab !== oldTab) return null;
      const agent = profiles.find(a => globalRosterAgent(a) && (spec.agentId != null
        ? String(a.agent_id) === String(spec.agentId) : (a.role?.id || a.role_id) === 'ordubashy'));
      if (!agent) { toast('The requested Focus pane is unavailable.'); return null; }
      if (state.scope !== 'global' || state.globalTab !== 'agents') await selectGlobal('agents');
      if (!live() || state.scope !== 'global' || state.globalTab !== 'agents') return null;
      await globalAgentsNavigate(agent.agent_id, {view: 'focus'});
      pane = _agpad;
      if (!live() || !eligible(pane) || String(pane.agentId) !== String(agent.agent_id)) return null;
    }
    if (pane.view !== 'focus') await agpadSetView(pane, 'focus');
    if (!live() || _agpad !== pane || pane.view !== 'focus' || !pane.focusMount?.isConnected) return null;
    const result = await agpadSurfaceTransition(pane, async () => {
    const board = pane.focusMount, shell = board.querySelector(':scope > .agfocus-surface');
    const transition = pane.surfaceTransition = (pane.surfaceTransition || 0) + 1;
    if (!shell || !await agpadFocusCanLeave(pane) || pane.surfaceTransition !== transition || !live() || _agpad !== pane || pane.focusMount !== board || pane.view !== 'focus') return null;
    const layout = board.querySelector('.agfocus-layout');
    if (!pane.surface) pane.surfaceScroll = layout?.scrollTop || 0;
    agpadSurfaceDispose(pane);
    const body = $('.agfocus-surface-body', shell), content = document.createElement('div');
    content.className = 'agfocus-expansion-content';
    body.replaceChildren(content);
    const surface = {kind: 'expansion', dead: false, cleanups: [], opener, beforeLeave: null};
    surface.ctx = {host: body};
    pane.surface = surface;
    board.classList.add('agfocus-surface-open'); shell.hidden = false;
    const current = () => !surface.dead && pane.surface === surface && _agpad === pane && pane.view === 'focus' && pane.focusMount === board && board.isConnected && agpadActive(pane, true);
    const session = {
      host: content, isCurrent: current,
      setTitle(value) { if (current()) { const title = String(value ?? ''); shell.setAttribute('aria-label', title); $('.agfocus-surface-title', shell).textContent = title; } },
      addHeaderAction(node) {
        if (!current()) return;
        node.classList.add('agfocus-surface-action');
        $('.agfocus-surface-bar', shell).append(node);
        session.onDispose(() => node.remove());
      },
      setBeforeLeave(fn) { if (current()) surface.beforeLeave = typeof fn === 'function' ? fn : null; },
      onDispose(fn) { if (typeof fn !== 'function') return; if (surface.dead) { try { fn(); } catch (_) {} } else surface.cleanups.push(fn); },
      async close() { return current() ? agpadSurfaceClose(pane) : false; },
    };
    session.setTitle(spec.title || '');
    agpadSurfacePaint(pane);
    $('[data-surface-close]', shell)?.focus({preventScroll: true});
    return {session, current, surface, mounting: Promise.resolve().then(() => spec.mount(content, session))};
    });
    if (!result?.session) return null;
    try {
      const dispose = await result.mounting;
      if (typeof dispose === 'function') result.session.onDispose(dispose);
      return result.current() ? result.session : null;
    } catch (_) {
      if (result.current()) { result.surface.beforeLeave = null; await agpadSurfaceClose(pane); toast('Could not open this content.'); }
      return null;
    }
  },
};


function agpadVisibility(p) {
  p.el.closest(".agsplit").classList.toggle("pad-off", !p.open);
  p.el.hidden = !p.open;
  p.el.closest(".agsplit")._agentPaneDividerRefresh?.();
  if (p.open) moveTInd(p.el, p.view);
}

function agpadPaint(p) {
  if (agpadWorkspaceView(p.view)) return;
  if (p.view === 'globalTasks') return;
  let html;
  if (!p.tasks) {
    html = tEmptyHtml(p.taskError ? "Tasks unavailable. Waiting for the next refresh…" : "Loading tasks…");
  } else {
    const groups = agpadGroups(p.tasks, p.agent);
    html = tSection("open", groups.open, { label: "Open tasks", canAdd: false, detailsOnly: true }) +
      tSection("waiting", groups.waiting, { label: "Waiting on", canAdd: false, detailsOnly: true }) +
      (groups.snoozed.length ? tSection("snoozed", groups.snoozed, { label: "Snoozed", canAdd: false, detailsOnly: true }) : '');
  }
  if (p.bodyHtml === html) return;
  p.bodyHtml = html;
  const body = $("#agpad-body", p.el), scroll = body.scrollTop;
  body.innerHTML = html;
  body.scrollTop = scroll;
  if (p.view === "tasks") tWireRows(body, true);
}

function agpadTick() {
  const p = _agpad;
  if (!agpadActive(p)) return;
  if (p.view === "timeline") agentTimelineTick(p);
  if (p.view === "expert_agents") expertAgentsTick(p);
  agpadWorkspaceTick(p);
  if (agpadWorkspaceView(p.view)) return;
  if (p.view === 'globalTasks') return;
  // A newly mounted pane must not read the previous project's task array.
  // Ask the existing shared refresh once, then follow its cache (including
  // optimistic task edits). All subsequent task requests belong to tasks.js.
  if (!p.tasksStarted) {
    p.tasksStarted = true;
    refreshTasks().then(() => {
      if (!agpadActive(p)) return;
      p.taskError = state.tasks === p.source && p.tasks === null;
      agpadTick();
    }).catch(() => {
      if (agpadActive(p)) { p.taskError = true; agpadPaint(p); }
    });
  }
  if (state.tasks !== p.source) { p.source = p.tasks = state.tasks; p.taskError = false; }
  agpadPaint(p);
}

// A cheap local reconciliation keeps edits in the shared task cache visible.
// Refresh only the visible agent pane.
setInterval(agpadTick, 1000);

function agpadInboxAge(at, unavailable = 'Time unavailable') {
  const checked = Date.parse(at);
  if (!Number.isFinite(checked)) return unavailable;
  const minutes = Math.max(0, Math.floor((Date.now() - checked) / 60000));
  const [amount, unit] = minutes >= 1440 ? [Math.floor(minutes / 1440), 'day']
    : minutes >= 60 ? [Math.floor(minutes / 60), 'hour'] : [minutes, 'minute'];
  return `${amount} ${unit}${amount === 1 ? '' : 's'} ago`;
}
