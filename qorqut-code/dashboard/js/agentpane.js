const AGPAD_POLL_MS = 12000;
let _agpad = null;

const WORKSPACE_SEED = [
  {key: "focus", display_name: "Focus", supported_roles: ["ordubashy"], renderer: "focus_board", presentation_actions: []},
];
const WORKSPACE_RENDERERS = new Map();
function registerWorkspaceRenderer(renderer, definition) {
  const named = /^[a-z][a-z0-9_]{0,63}$/;
  if (typeof renderer !== "string" || !named.test(renderer)) throw new Error("Workspace renderer name is malformed.");
  if (WORKSPACE_RENDERERS.has(renderer)) throw new Error(`Workspace renderer ${renderer} is already registered.`);
  const {mount, tick, dispose, leading, views} = definition || {};
  if (!definition || typeof definition !== "object" || typeof mount !== "function"
      || [tick, dispose].some(value => value !== undefined && typeof value !== "function")
      || (leading !== undefined && typeof leading !== "boolean") || !views || typeof views !== "object" || Array.isArray(views)) {
    throw new Error(`Workspace renderer ${renderer} has a malformed definition.`);
  }
  const entries = Object.entries(views);
  if (entries.some(([key, view]) => !named.test(key) || !view || typeof view.label !== "string" || !view.label || typeof view.icon !== "string")) {
    throw new Error(`Workspace renderer ${renderer} has a malformed view.`);
  }
  WORKSPACE_RENDERERS.set(renderer, {mount, tick, dispose, leading: !!leading});
  if (typeof T_VIEW_LABEL === "object" && typeof T_VIEW_ICON === "object") {
    for (const [key, view] of entries) { T_VIEW_LABEL[key] = view.label; T_VIEW_ICON[key] = view.icon; }
  }
}
window.registerWorkspaceRenderer = registerWorkspaceRenderer;
registerWorkspaceRenderer("focus_board", {
  mount: p => agfocusMount(p), tick: p => agfocusTick(p), leading: true,
  views: {focus: {label: "Focus", icon: typeof T_VIEW_ICON === "object" ? T_VIEW_ICON.focus || "" : ""}},
});

let extensionLoadPending = null;
function extensionsLoad() {
  extensionLoadPending ||= (async () => {
    const entries = coreData(await api("/root/extensions")).extensions;
    if (!Array.isArray(entries)) return;
    const seen = new Set();
    const add = path => new Promise((resolve, reject) => {
      const script = path.endsWith(".js"), node = document.createElement(script ? "script" : "link");
      if (script) node.src = path; else { node.rel = "stylesheet"; node.href = path; }
      node.onload = () => resolve();
      node.onerror = () => reject(new Error(`Extension asset ${path} did not load.`));
      (document.head || document.body).appendChild(node);
    });
    for (const entry of entries) {
      if (!entry || typeof entry.id !== "string" || seen.has(entry.id)) continue;
      seen.add(entry.id);
      try {
        const [scripts, styles] = [["scripts", "js"], ["styles", "css"]].map(([kind, suffix]) => {
          const list = entry.assets && entry.assets[kind];
          if (list === undefined) return [];
          if (!Array.isArray(list)) throw new Error("Extension asset list is malformed.");
          return [...new Set(list)].map(path => {
            const match = typeof path === "string" && !path.includes("..") && /^\/extensions\/([a-z][a-z0-9_-]{0,63})\/assets\/[A-Za-z0-9._-]+\.(js|css)$/.exec(path);
            if (!match || match[1] !== entry.id || match[2] !== suffix) throw new Error(`Extension asset ${path} is not allowed.`);
            return path;
          });
        });
        await Promise.all(styles.map(add));
        for (const path of scripts) await add(path);
      } catch (_) {}
    }
  })().catch(() => {});
  return extensionLoadPending;
}

let workspaceDeclaration = null, workspaceDeclarationAsked = false, workspaceDeclarationPending = null;
function workspaceTypes() { return (workspaceDeclaration || WORKSPACE_SEED).filter(type => type.key !== "threads" && type.renderer !== "threads"); }
function workspaceType(key) { return workspaceTypes().find(type => type.key === key) || null; }
function workspaceRenderer(type) { return type && WORKSPACE_RENDERERS.get(type.renderer)?.mount || null; }

const AGPAD_RETIRED_PANE_VIEWS = new Set(["project", "campaign_review", "status", "inbox", "activity", "attentionBoard", "viewbox"]);
function agentPaneViewAllowed(roleId, view) {
  if (view === "context_graph") return roleId === "ordubashy" || roleId === "learning-applier";
  if (["timeline", "journal", "files", "explorer", "expert_agents", "agentic_layer"].includes(view)) {
    return roleId === "ordubashy" && typeof testingModeEnabled === "function" && testingModeEnabled();
  }
  if (view === "work" || view === "scheduled") return roleId === "ordubashy";
  if (view === "calendar" && !(typeof calendarConnection === "object" && calendarConnection.connected())) return false;
  return view !== "threads" && !AGPAD_RETIRED_PANE_VIEWS.has(view);
}
function agentPaneViews(scope, roleId, base = [], browser = false, agentId = null) {
  const leading = [], trailing = [];
  for (const type of roleId ? workspaceTypes() : []) {
    if (type.supported_roles.includes(roleId)) (WORKSPACE_RENDERERS.get(type.renderer)?.leading ? leading : trailing).push(type.key);
  }
  const personal = typeof agentWorkspaceViews === 'function' ? agentWorkspaceViews(scope, roleId) : [];
  leading.unshift(...personal.filter(view => !['journal', 'calendar', 'context_graph'].includes(view)));
  if (roleId === "ordubashy") leading.push("timeline");
  if (roleId === "learning-applier") leading.push("changes");
  if (browser || roleId === "ordubashy") leading.push("browser");
  if (roleId === "ordubashy") leading.push("desktop");
  return [...new Set([...leading, ...base,
    ...personal.filter(view => ['calendar', 'context_graph', 'journal'].includes(view)), ...(roleId === "ordubashy" ? ["work", "explorer", "files", "expert_agents"] : []),
    ...(roleId === "ordubashy" ? ["oncall", "scheduled"] : []), ...trailing])]
    .filter(view => agentPaneViewAllowed(roleId, view));
}

const AGPAD_FOCUS_SURFACES = new Set(["browser", "desktop", "calendar"]);
function agpadFocusSurfaces(p) { return !!p.agentId && p.views.includes("focus"); }
function agpadHeadViews(p) {
  const tabless = agpadFocusSurfaces(p) ? AGPAD_FOCUS_SURFACES : new Set(p.workspaceRole === "ordubashy" ? ["desktop"] : []);
  return p.views.filter(view => !tabless.has(view) && agentPaneViewAllowed(p.workspaceRole, view));
}
function agpadHeadActive(p, view) {
  if (agpadFocusSurfaces(p) && AGPAD_FOCUS_SURFACES.has(view)) return "focus";
  return view === "desktop" && p.workspaceRole === "ordubashy" ? "browser" : view;
}
function agpadModeKey(p) { return p.agentId ? `agpad:mode:${p.agentId}` : null; }
function agpadBrowserTab(p) { return typeof agbrowserTab === "function" && agbrowserTab(p); }

function workspaceTypesLoad() {
  if (workspaceDeclarationAsked) return workspaceDeclarationPending;
  workspaceDeclarationAsked = true;
  const strings = list => Array.isArray(list) ? list.filter(item => typeof item === "string") : [];
  const normalize = value => ({key: value.key, display_name: typeof value.display_name === "string" ? value.display_name : value.key,
    supported_roles: strings(value.supported_roles), renderer: typeof value.renderer === "string" ? value.renderer : "",
    presentation_actions: strings(value.presentation_actions),
    lists: (Array.isArray(value.lists) ? value.lists : []).filter(item => item && typeof item === "object" && [item.id, item.label, item.icon].every(text => typeof text === "string")
      && Array.isArray(item.record_types) && item.record_types.every(type => typeof type === "string"))
      .map(({id, label, icon, record_types}) => ({id, label, icon, record_types: [...record_types]}))});
  workspaceDeclarationPending = extensionsLoad().then(() => post("/root/operations/workspace_types", {})).then(result => {
    const types = coreData(result)?.types;
    if (Array.isArray(types)) {
      workspaceDeclaration = types.filter(value => value && typeof value === "object" && typeof value.key === "string" && value.key
        && value.key !== "threads" && value.renderer !== "threads").map(normalize);
    }
    if (typeof T_VIEW_LABEL === "object" && typeof T_VIEW_ICON === "object") {
      for (const type of workspaceDeclaration || []) {
        if (type.renderer !== "record_lists") continue;
        if (type.display_name) T_VIEW_LABEL[type.key] = type.display_name;
        const icon = typeof recordListIcon === "function" && type.lists.length ? recordListIcon(type.lists[0].icon) : "";
        if (icon) T_VIEW_ICON[type.key] = icon;
      }
    }
    return workspaceDeclaration;
  }).catch(() => workspaceDeclaration).finally(() => {
    workspaceDeclarationPending = null;
    if (_agpad) agpadWorkspaceViewsSync(_agpad);
  });
  return workspaceDeclarationPending;
}

function agpadWorkspaceViewsSync(p) {
  if (!p.workspaceRole) return;
  const joined = list => list.join("\u0000");
  const views = agentPaneViews(p.workspaceScope, p.workspaceRole, p.workspaceBase, agpadBrowserTab(p), p.agentId);
  if (joined(views) === joined(p.views)) return;
  const before = joined(agpadHeadViews(p));
  p.views = views;
  // Only the tab row is redrawn over Focus: remounting it would close what the owner had opened.
  if (agpadFocusSurfaces(p) && p.view === "focus") {
    if (before !== joined(agpadHeadViews(p))) agpadHeadRepaint(p);
    return;
  }
  agpadSetView(p, views.includes(p.view) ? p.view : views[0]);
}

if (typeof testingModeSubscribe === 'function') testingModeSubscribe(() => {
  if (_agpad?.workspaceRole === 'ordubashy') agpadWorkspaceViewsSync(_agpad);
});
// global-calendar.js loads after this file, so the first agent pane starts the watch and the one start-up check.
let agpadCalendarWatched = false;
// What only decides which further tabs and launchers there are waits for the first content of the page.
const agpadLater = run => { if (typeof pageStart === "undefined") run(); else pageStart.later(run); };
function agpadCalendarWatch() {
  if (agpadCalendarWatched || typeof calendarConnection !== "object") return;
  agpadCalendarWatched = true;
  calendarConnection.subscribe(() => {
    const p = _agpad;
    if (!p) return;
    if (agpadFocusSurfaces(p) && p.view !== "calendar") p.views = agentPaneViews(p.workspaceScope, p.workspaceRole, p.workspaceBase, agpadBrowserTab(p), p.agentId);
    else agpadWorkspaceViewsSync(p);
    p.focusSurfaces?.paint?.();
  });
  agpadLater(() => void calendarConnection.check());
}

function agpadWorkspaceMount(p, view) {
  if (!agentPaneViewAllowed(p.workspaceRole, view)) return;
  if (view === "files") { agentFilesMount(p); return; }
  if (view === "work") { agentWorkMount(p); return; }
  if (view === "explorer") { agentExplorerMount(p); return; }
  if (view === "expert_agents") { expertAgentsMount(p); return; }
  if (view === "oncall") { oncallMount(p); return; }
  if (view === "scheduled") { scheduledMount(p); return; }
  if (view === "timeline" && p.workspaceRole === "ordubashy") { agentTimelineMount(p); return; }
  if (view === "changes" && p.workspaceRole === "learning-applier") { overseerMount(p); return; }
  if (typeof agentWorkspaceMount === 'function' && agentWorkspaceMount(p, view)) return;
  if (view === "desktop" && p.workspaceRole === "ordubashy") { agfocusDesktopMount(p); return; }
  if (view === "browser" && typeof agbrowserMount === "function") { agbrowserMount(p); return; }
  const type = workspaceType(view);
  const barred = type && p.workspaceRole && !type.supported_roles.includes(p.workspaceRole);
  const mount = !barred && workspaceRenderer(type);
  if (mount) mount(p); else workspaceUnsupportedMount(p, type);
}

function workspaceUnsupportedMount(p, type) {
  const body = $("#agpad-body", p.el);
  if (!body) return;
  const key = type ? type.key : p.view, first = p.views[0];
  const reason = !type ? `No workspace type named “${key}” is installed.`
    : p.workspaceRole && !type.supported_roles.includes(p.workspaceRole) ? `${type.display_name} is not available to this agent's role.`
    : !workspaceRenderer(type) ? `This dashboard has no renderer for ${type.display_name}${type.renderer ? ` (${type.renderer})` : ""}.`
    : `${type.display_name} cannot be shown here.`;
  body.innerHTML = `<section class="agpad-unsupported" role="status"><div class="global-eyebrow">Workspace</div>
    <h2>Unsupported workspace</h2><p>${esc(reason)}</p><p class="muted">Nothing is shown for “${esc(key)}” instead of an empty pane.</p>
    <button type="button" class="quiet" data-workspace-back>Back to ${esc(T_VIEW_LABEL[first] || "the pane")}</button></section>`;
  const back = $("[data-workspace-back]", body);
  if (back) back.onclick = () => agpadSetView(p, first);
}

function agTakeLinkedWorkspace(hash) {
  if (hash && location.hash && location.hash !== hash) return null;
  const requested = new URLSearchParams(location.search || "").get("workspace");
  if (!requested) return null;
  const url = new URL(location.href);
  url.searchParams.delete("workspace");
  history.replaceState(null, "", url);
  return requested;
}

function agpadRequestView(p, view) {
  if (typeof view !== "string" || !(p.views.includes(view) || /^[a-z][a-z0-9_]{0,63}$/.test(view))) return false;
  const later = (load, ready) => {
    if (!p.viewShown) agpadSetView(p, p.views[0]);
    const pending = p.pendingView = {view};
    return load().then(() => {
      if (p.pendingView !== pending) return false;
      p.pendingView = null;
      return _agpad === p && ready() ? agpadRequestView(p, view) : false;
    });
  };
  if (view === "calendar" && typeof calendarConnection === "object" && calendarConnection.state === "unknown") {
    return later(() => calendarConnection.check(), () => calendarConnection.connected());
  }
  if (!agentPaneViewAllowed(p.workspaceRole, view) || view === "tables") return false;
  if (!p.views.includes(view) && !workspaceType(view)) {
    const loading = p.workspaceRole ? workspaceTypesLoad() : null;
    return loading ? later(() => loading, () => workspaceType(view)) : false;
  }
  if (!p.views.includes(view)) p.views.push(view);
  const moved = agpadSetView(p, view), shown = () => _agpad === p && agpadShownView(p) === view;
  return moved?.then ? moved.then(shown) : shown();
}

function agpadWorkspaceTick(p) {
  for (const view of p.views) {
    const tick = WORKSPACE_RENDERERS.get(workspaceType(view)?.renderer)?.tick;
    if (typeof tick === "function") tick(p);
  }
}

function agentPaneDividerMount(root) {
  const divider = root?.querySelector?.("[data-agent-pane-divider]"), chat = root?.querySelector?.(".chat.agentchat");
  const terminal = root?.querySelector?.(".global-agent-session") || chat, pane = root?.querySelector?.(".agpad");
  if (!root || !divider || !chat || !terminal || !pane || !root.style) return () => {};
  const preset = 1 / 2.15, stored = Number(ls("agent-pane-ratio"));
  let ratio = Number.isFinite(stored) && stored > 0 && stored < 1 ? stored : preset;
  let preferred = ratio, shield = null, dragging = false;
  const span = () => {
    const left = terminal.getBoundingClientRect(), right = pane.getBoundingClientRect();
    return {start: left.left, width: Math.max(0, left.width + right.width), handle: divider.getBoundingClientRect()};
  };
  const bounds = () => {
    const {width} = span();
    if (!width) return [0, 1];
    const low = 260 / width, high = 1 - 240 / width;
    return low <= high ? [low, high] : [.5, .5];
  };
  const apply = next => {
    const [low, high] = bounds();
    ratio = Math.min(high, Math.max(low, Number(next) || preset));
    root.style.setProperty("--ag-chat-fr", `${ratio}fr`);
    root.style.setProperty("--ag-pane-fr", `${1 - ratio}fr`);
    for (const [name, value] of [["min", low], ["max", high], ["now", ratio]]) divider.setAttribute(`aria-value${name}`, String(Math.round(value * 100)));
  };
  const save = () => { preferred = ratio; ls("agent-pane-ratio", String(ratio)); };
  apply(ratio);
  const finish = () => {
    if (!dragging) return;
    dragging = false;
    divider.classList.remove("dragging");
    root.classList.remove("agent-pane-dragging");
    shield?.remove();
    shield = null;
    save();
  };
  const move = event => {
    if (!dragging) return;
    const {start, width, handle} = span();
    if (width) apply((event.clientX - start - handle.width / 2) / width);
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
    for (const type of ["pointerup", "pointercancel"]) shield.addEventListener(type, finish, {once: true});
    document.body.appendChild(shield);
    divider.setPointerCapture?.(event.pointerId);
    window.addEventListener("blur", finish);
  };
  const keys = event => {
    const {key} = event;
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(key)) return;
    event.preventDefault();
    apply(key === "ArrowLeft" ? ratio - .03 : key === "ArrowRight" ? ratio + .03 : bounds()[key === "Home" ? 0 : 1]);
    save();
  };
  const listeners = [["pointerdown", begin], ["pointermove", move], ["pointerup", finish], ["pointercancel", finish], ["keydown", keys]];
  for (const [type, listener] of listeners) divider.addEventListener(type, listener);
  root._agentPaneDividerRefresh = () => apply(preferred);
  const resize = typeof ResizeObserver === "function" ? new ResizeObserver(() => { if (!dragging) apply(preferred); }) : null;
  resize?.observe(root);
  return () => {
    finish();
    resize?.disconnect();
    window.removeEventListener("blur", finish);
    for (const [type, listener] of listeners) divider.removeEventListener(type, listener);
    delete root._agentPaneDividerRefresh;
  };
}

const agpadPairedView = p => p?.view === 'focus' || p?.view === 'explorer' || p?.view === 'work';
function agpadDispose() {
  if (_agpad) agpadSurfaceDispose(_agpad);
  if (_agpad?.workspaceFrame && typeof agentWorkspacePairedDetach === 'function') agentWorkspacePairedDetach(_agpad.workspaceFrame.contentWindow);
  else if (agpadPairedView(_agpad) && typeof agentWorkspacePairedRecord === 'function') agentWorkspacePairedRecord(window, null, null);
  _agpad?.workspaceDispose?.();
  agpadKeepLeft(_agpad);
  for (const renderer of WORKSPACE_RENDERERS.values()) if (_agpad && renderer.dispose) renderer.dispose(_agpad);
  _agpad?.dividerDispose?.();
  _agpad?.tabsResize?.disconnect();
  _agpad = null;
}

function agpadActive(p, allowHidden = false) {
  return p && _agpad === p && p.agent && p.open && (allowHidden || !document.hidden) && p.isCurrent() && p.el.isConnected && $("#agpad") === p.el;
}

const agpadLeft = new Map();
function agpadKeepLeft(p) {
  if (p?.agentId) agpadLeft.set(p.agentId, {workState: p.workState, explorerState: p.explorerState, filesState: p.filesState});
}
function agpadScrollBack(el, top) {
  let left = top > 0 ? top : null;
  for (const type of ['wheel', 'pointerdown', 'keydown']) el.addEventListener(type, () => { left = null; }, {once: true, passive: true});
  return () => {
    if (left === null) return;
    el.scrollTop = left;
    if (Math.abs(el.scrollTop - left) < 2) left = null;
  };
}

function agpadMount(name, el, options = {}) {
  if (_agpad) agpadSurfaceDispose(_agpad);
  if (_agpad?.workspaceFrame && typeof agentWorkspacePairedDetach === 'function') agentWorkspacePairedDetach(_agpad.workspaceFrame.contentWindow);
  else if (agpadPairedView(_agpad) && typeof agentWorkspacePairedRecord === 'function') agentWorkspacePairedRecord(window, null, null);
  _agpad?.workspaceDispose?.();
  agpadKeepLeft(_agpad);
  _agpad?.dividerDispose?.();
  _agpad?.tabsResize?.disconnect();
  const workspaceScope = options.workspaceScope || (state.scope === "global" ? "global" : "project");
  const workspaceBase = options.views || [];
  const p = _agpad = {project: state.project, agent: name, el, view: "", views: [], ...options,
    workspaceScope, workspaceBase, workspaceRole: options.workspaceRole || null, ...agpadLeft.get(options.agentId), open: !!name};
  let initialView = options.initialView || agpadRememberedView(p) || (typeof agentWorkspaceDefault === 'function' && agentWorkspaceDefault(p));
  if (initialView === "desktop" && p.workspaceRole !== "ordubashy" && workspaceScope === "global") initialView = "browser";
  if (initialView === "browser") p.browserRequested = true;
  p.views = agentPaneViews(workspaceScope, p.workspaceRole, workspaceBase, agpadBrowserTab(p), p.agentId);
  if (p.agentId) agpadCalendarWatch();
  if (p.workspaceRole) agpadLater(() => void workspaceTypesLoad());
  if (typeof agbrowserDiscover === "function") agpadLater(() => { if (_agpad === p) agbrowserDiscover(p); });
  p.dividerDispose = agentPaneDividerMount(el.closest?.(".agsplit"));
  agpadVisibility(p);
  if (!name) { el.innerHTML = ""; return; }
  el.onclick = e => {
    const row = e.target.closest(".trow");
    if (row && !row.closest(".agfocus") && agpadActive(p)) tOpenTask(row.dataset.id);
  };
  if (!initialView || !agpadRequestView(p, initialView)) agpadSetView(p, p.views[0]);
}

function agpadRememberedView(p) {
  let view = null;
  try { view = p.agentId && sessionStorage.getItem(`agpad:view:${p.agentId}`); } catch (_) {}
  return view && agentPaneViewAllowed(p.workspaceRole, view) ? view : null;
}
function agpadRememberView(p, view) {
  try { if (p.agentId) sessionStorage.setItem(`agpad:view:${p.agentId}`, view); } catch (_) {}
}

function agpadAnimateContent(host) {
  if (!host?.animate || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  host.getAnimations().forEach(animation => animation.cancel());
  host.animate([{opacity:0, transform:'translateY(5px)'}, {opacity:1, transform:'none'}], {duration:180, easing:'cubic-bezier(.2,.8,.2,1)'});
}

function agpadHeadHtml(p) { return tHead({view: agpadHeadActive(p, p.view), views: agpadHeadViews(p), bodyId: "agpad-body", taskTools: false}); }
function agpadHeadWire(p, from) {
  tWireHead(p.el, agpadHeadActive(p, from), next => {
    let view = next;
    if (next === "browser" && p.workspaceRole === "ordubashy" && p.views.includes("desktop")) {
      const key = agpadModeKey(p);
      view = (p.browserMode || (key && ls(key))) === "desktop" ? "desktop" : "browser";
    }
    if (view !== p.view || (view === "focus" && p.surface)) agpadSetView(p, view);
  });
  if (typeof tip === 'function') {
    for (const tab of p.el.querySelectorAll(':scope > .thead .ttab')) tip(tab, () => tab.classList.contains('on') ? '' : esc(tab.getAttribute('aria-label') || ''));
  }
  p.tabsResize?.disconnect();
  if (typeof ResizeObserver === 'function' && typeof moveTInd === 'function' && $('.ttab.on', p.el)) {
    p.tabsResize = new ResizeObserver(() => moveTInd(p.el));
    for (const selector of ['.ttabs', '.ttab.on']) p.tabsResize.observe($(selector, p.el));
  }
  if (typeof waitingMark !== 'undefined') waitingMark.paint();
  const focusTab = agpadFocusSurfaces(p) ? $('.ttab[data-v="focus"]', p.el) : null;
  if (focusTab) focusTab.onclick = () => { if (p.view !== "focus" || p.surface) agpadSetView(p, "focus"); };
}
function agpadHeadRepaint(p) {
  const next = document.createElement("template");
  next.innerHTML = agpadHeadHtml(p);
  $(":scope > .thead", p.el).replaceWith($(".thead", next.content));
  agpadHeadWire(p, p.view);
  agfocusPaint(p);
}

function agpadSetView(p, view, leaveChecked = false) {
  if (_agpad !== p || !p.views.includes(view) || !agentPaneViewAllowed(p.workspaceRole, view)) return;
  if (agpadFocusSurfaces(p)) {
    if (AGPAD_FOCUS_SURFACES.has(view)) return agpadSurfaceRequest(p, view, leaveChecked);
    if (view === "focus" && p.view === "focus" && p.surface) return agpadSurfaceClose(p);
  }
  if (!leaveChecked && (p.workspaceFrame || p.journalMount || p.surface?.beforeLeave || p.focusWorkspace?.isOpen?.() || p.explorerWorkspace?.isOpen?.() || p.workWorkspace?.isOpen?.()
      || (agpadPairedView(p) && typeof agentWorkspacePairedBusy === 'function' && agentWorkspacePairedBusy())) && typeof agentWorkspaceCanLeave === 'function') {
    const {workspaceFrame, journalMount, surface, view: prior} = p;
    return agentWorkspaceCanLeave(p).then(ok => {
      if (ok && _agpad === p && p.workspaceFrame === workspaceFrame && p.journalMount === journalMount && p.surface === surface && p.view === prior) return agpadSetView(p, view, true);
    });
  }
  if (p.workspaceFrame && typeof agentWorkspacePairedDetach === 'function') agentWorkspacePairedDetach(p.workspaceFrame.contentWindow);
  else if (agpadPairedView(p) && typeof agentWorkspacePairedRecord === 'function') agentWorkspacePairedRecord(window, null, null);
  agpadSurfaceDispose(p);
  p.workspaceDispose?.();
  p.workspaceDispose = null;
  const from = p.view;
  if (from === "desktop") p.desktopRequest = (p.desktopRequest || 0) + 1;
  if (from === "browser") p.browserRequest = (p.browserRequest || 0) + 1;
  if (view !== from) p.pendingView = null;
  p.view = view;
  p.viewShown = true;
  if (typeof agentWorkspaceViewChanged === 'function') agentWorkspaceViewChanged(p);
  if (view === "browser" || view === "desktop") {
    p.browserMode = view;
    const modeKey = agpadModeKey(p);
    if (modeKey) ls(modeKey, view);
  }
  agpadRememberView(p, view);
  p.el.innerHTML = agpadHeadHtml(p);
  agpadHeadWire(p, from);
  agpadWorkspaceMount(p, view);
  if (view !== from) agpadAnimateContent($('#agpad-body', p.el));
  agpadTick();
}

// ------------------------------------------------------------ Focus nested surfaces
function agpadShownView(p) { return p.surface ? p.surface.kind : p.view; }

function agpadSurfaceRequest(p, kind, leaveChecked) {
  if (!AGPAD_FOCUS_SURFACES.has(kind) || !p.views.includes(kind) || !agentPaneViewAllowed(p.workspaceRole, kind)) return;
  const onFocus = () => p.view === "focus" && p.focusMount?.isConnected;
  const open = () => { if (_agpad === p && onFocus()) return agpadSurfaceOpen(p, kind); };
  if (onFocus()) return open();
  const moved = agpadSetView(p, "focus", leaveChecked);
  if (moved?.then) return moved.then(open);
  open();
}

const AGPAD_SURFACE_TITLE = {browser: "Browser", desktop: "Desktop", calendar: "Calendar"};
async function agpadSurfaceOpen(p, kind) {
  return agpadSurfaceTransition(p, () => agpadSurfaceOpenNow(p, kind));
}
async function agpadSurfaceOpenNow(p, kind) {
  if (!AGPAD_FOCUS_SURFACES.has(kind) || !p.views.includes(kind) || !agentPaneViewAllowed(p.workspaceRole, kind)) return;
  const board = p.focusMount, shell = board?.querySelector(":scope > .agfocus-surface");
  if (!shell || (kind === "desktop" && p.workspaceRole !== "ordubashy")) return;
  const transition = p.surfaceTransition = (p.surfaceTransition || 0) + 1;
  if (!await agpadFocusCanLeave(p) || p.surfaceTransition !== transition || _agpad !== p || p.focusMount !== board || p.view !== 'focus') return;
  const layout = board.querySelector(".agfocus-layout"), switching = !!p.surface;
  if (!switching) p.surfaceScroll = layout?.scrollTop || 0;
  agpadSurfaceDispose(p);
  const body = $(".agfocus-surface-body", shell), surface = {kind, dead: false, cleanups: []};
  const current = () => !surface.dead && p.surface === surface && p.view === "focus" && agpadActive(p) && body.isConnected;
  surface.ctx = {kind, host: body, minHeight: 240, current,
    onDispose: fn => surface.cleanups.push(fn),
    reset: () => surface.cleanups.splice(0).reverse().forEach(fn => fn())};
  p.surface = surface;
  board.classList.add("agfocus-surface-open");
  const title = AGPAD_SURFACE_TITLE[kind] || "";
  shell.hidden = false;
  shell.setAttribute("aria-label", title);
  $(".agfocus-surface-title", shell).textContent = title;
  p.pendingView = null;
  if (kind === "browser" || kind === "desktop") {
    p.browserMode = kind;
    const modeKey = agpadModeKey(p);
    if (modeKey) ls(modeKey, kind);
  }
  agpadRememberView(p, kind);
  if (kind === "desktop") agfocusDesktopMount(p, surface.ctx);
  else if (kind === "browser" && typeof agbrowserMount === "function") agbrowserMount(p, false, surface.ctx);
  else if (kind === "calendar" && typeof calendarMount === "function") {
    const page = document.createElement("div");
    page.className = "agent-calendar-host";
    body.classList.add("agfocus-calendar-body");
    body.replaceChildren(page);
    surface.cleanups.push(calendarMount(page, {isCurrent: current}));
  }
  agpadSurfacePaint(p);
  agpadAnimateContent(body);
  if (!switching) $("[data-surface-close]", shell)?.focus({preventScroll: true});
}

function agpadSurfaceDispose(p) {
  const surface = p.surface;
  if (!surface) return;
  p.surface = null;
  surface.dead = true;
  for (const fn of surface.cleanups.splice(0).reverse()) { try { fn(); } catch (_) {} }
  const {host} = surface.ctx;
  host.replaceChildren();
  host.className = "agfocus-surface-body";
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

function agpadSurfaceTransition(p, action) {
  if (p.surfaceTransitionPending) return p.surfaceTransitionPending;
  const pending = p.surfaceTransitionPending = Promise.resolve().then(action);
  pending.finally(() => { if (p.surfaceTransitionPending === pending) p.surfaceTransitionPending = null; }).catch(() => {});
  return pending;
}
function agpadSurfaceBeforeLeave(surface) {
  if (!surface.beforeLeave) return Promise.resolve(true);
  if (surface.leavePending) return surface.leavePending;
  const pending = surface.leavePending = Promise.resolve().then(() => surface.beforeLeave());
  pending.finally(() => { if (surface.leavePending === pending) surface.leavePending = null; }).catch(() => {});
  return pending;
}

async function agpadFocusCanLeave(p) {
  if (!p) return true;
  const surface = p.surface, workspace = p.focusWorkspace;
  const same = () => _agpad === p && p.surface === surface && p.focusWorkspace === workspace;
  if (surface?.beforeLeave && !await agpadSurfaceBeforeLeave(surface)) return false;
  if (!same()) return false;
  if (!workspace?.isOpen?.()) return true;
  await workspace.close();
  return same() && !workspace.isOpen?.();
}

function agpadSurfacePaint(p) { p.focusSurfaces?.setActive(p.surface ? p.surface.kind : null); }

let focusExpansionGeneration = 0;
// open({agentId?, title?, mount(host, session)}) shows a record over Focus and resolves to the session, or null.
window.focusExpansion = {
  async open(spec) {
    if (!spec || typeof spec.mount !== 'function' || (typeof embeddedAgentPane !== 'undefined' && embeddedAgentPane)) return null;
    if (_agpad?.surfaceTransitionPending && _agpad.surface?.beforeLeave) {
      await _agpad.surfaceTransitionPending;
      return null;
    }
    const generation = ++focusExpansionGeneration, opener = document.activeElement;
    const live = () => generation === focusExpansionGeneration;
    const eligible = p => p && p.agentId && agpadActive(p, true) && agpadFocusSurfaces(p);
    const onAgentsPage = () => state.scope === 'global' && state.globalTab === 'agents';
    const asked = spec.agentId != null ? String(spec.agentId) : null;
    let pane = _agpad;
    if (!eligible(pane) || (asked !== null && String(pane.agentId) !== asked)) {
      const place = () => [_agpad, _agpad?.view, _agpad?.surface, state.scope, state.globalTab];
      const before = place();
      const profiles = await loadGlobalAgentProfiles().catch(() => []);
      if (!live() || place().some((value, i) => value !== before[i])) return null;
      const agent = profiles.find(a => globalRosterAgent(a) && (asked !== null ? String(a.agent_id) === asked : (a.role?.id || a.role_id) === 'ordubashy'));
      if (!agent) { say('This cannot be opened: its agent is not available.', {error: true}); return null; }
      if (!onAgentsPage()) await selectGlobal('agents');
      if (!live() || !onAgentsPage()) return null;
      await globalAgentsNavigate(agent.agent_id, {view: 'focus'});
      pane = _agpad;
      if (!live() || !eligible(pane) || String(pane.agentId) !== String(agent.agent_id)) return null;
    }
    if (pane.view !== 'focus') await agpadSetView(pane, 'focus');
    const focused = () => _agpad === pane && pane.view === 'focus';
    if (!live() || !focused() || !pane.focusMount?.isConnected) return null;
    const opened = await agpadSurfaceTransition(pane, async () => {
      const board = pane.focusMount, shell = board.querySelector(':scope > .agfocus-surface');
      const transition = pane.surfaceTransition = (pane.surfaceTransition || 0) + 1;
      if (!shell || !await agpadFocusCanLeave(pane) || pane.surfaceTransition !== transition || !live() || !focused() || pane.focusMount !== board) return null;
      if (!pane.surface) pane.surfaceScroll = board.querySelector('.agfocus-layout')?.scrollTop || 0;
      agpadSurfaceDispose(pane);
      const body = $('.agfocus-surface-body', shell), content = document.createElement('div');
      content.className = 'agfocus-expansion-content';
      body.replaceChildren(content);
      const surface = pane.surface = {kind: 'expansion', dead: false, cleanups: [], opener, beforeLeave: null, ctx: {host: body}};
      board.classList.add('agfocus-surface-open');
      shell.hidden = false;
      const current = () => !surface.dead && pane.surface === surface && focused() && pane.focusMount === board && board.isConnected && agpadActive(pane, true);
      const session = {
        host: content, isCurrent: current,
        setTitle(value) {
          if (!current()) return;
          const title = String(value ?? '');
          shell.setAttribute('aria-label', title);
          $('.agfocus-surface-title', shell).textContent = title;
        },
        addHeaderAction(node) {
          if (!current()) return;
          node.classList.add('agfocus-surface-action');
          $('.agfocus-surface-bar', shell).append(node);
          session.onDispose(() => node.remove());
        },
        setBeforeLeave(fn) { if (current()) surface.beforeLeave = typeof fn === 'function' ? fn : null; },
        onDispose(fn) {
          if (typeof fn !== 'function') return;
          if (!surface.dead) surface.cleanups.push(fn);
          else try { fn(); } catch (_) {}
        },
        async close() { return current() ? agpadSurfaceClose(pane) : false; },
      };
      session.setTitle(spec.title || '');
      agpadSurfacePaint(pane);
      $('[data-surface-close]', shell)?.focus({preventScroll: true});
      return {session, current, surface, mounting: Promise.resolve().then(() => spec.mount(content, session))};
    });
    if (!opened?.session) return null;
    const {session, current, surface, mounting} = opened;
    try {
      const dispose = await mounting;
      if (typeof dispose === 'function') session.onDispose(dispose);
      return current() ? session : null;
    } catch (_) {
      if (current()) { surface.beforeLeave = null; await agpadSurfaceClose(pane); say('Could not open this.', {at: pane.el, error: true}); }
      return null;
    }
  },
};

function agpadVisibility(p) {
  const split = p.el.closest(".agsplit");
  split.classList.toggle("pad-off", !p.open);
  p.el.hidden = !p.open;
  split._agentPaneDividerRefresh?.();
  if (p.open) moveTInd(p.el, p.view);
}

function agpadTick() {
  const p = _agpad;
  if (!agpadActive(p)) return;
  if (p.view === "timeline") agentTimelineTick(p);
  if (p.view === "expert_agents") expertAgentsTick(p);
  if (p.view === "scheduled") scheduledTick(p);
  agpadWorkspaceTick(p);
}

setInterval(agpadTick, 1000);
