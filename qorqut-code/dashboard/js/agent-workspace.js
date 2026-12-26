const AGENT_WORKSPACE_PROJECT_KEY = 'agent-workspace:project:v1';
const embeddedTablesView = () => {
  const params = new URLSearchParams(location.search), view = params.get('agent-pane-embed');
  return view === 'tables' || (view === 'project' && params.get('section') === 'tables');
};
const agentWorkspaceEmbedded = () => new URLSearchParams(location.search).has('agent-pane-embed');
// `offered` is the pane's own list: a project has no Tables section there (the shared drawer covers it).
const agentWorkspaceSections = (project, offered) => project === 'global' ? [['overview', 'Overview'], ['costs', 'Costs'], ['context', 'Context'], ['tables', 'Tables']]
  : [['tasks', 'Tasks'], ['progress', 'Progress'], ...(offered ? [] : [['tables', 'Tables']])];
const agentWorkspaceSectionKey = project => 'agent-workspace:section:v1' + (project === 'global' ? ':global' : '');
const agentWorkspaceSection = (project, section = ls(agentWorkspaceSectionKey(project)), role = null) => {
  const sections = agentWorkspaceSections(project, !!role);
  return sections.some(([key]) => key === section) ? section : sections[0][0];
};
function agentWorkspaceSnapshot() { return structuredClone({projects: state.projects, session: state.session}); }

Object.assign(T_VIEW_LABEL, {project: 'Project management', global_context: 'Context', journal: 'Journal', calendar: 'Calendar', context_graph: 'Context graph', agentic_layer: 'Agentic layer'});
Object.assign(T_VIEW_ICON, Object.fromEntries(Object.entries({
  project: '<rect x="3" y="7" width="18" height="14" rx="2"/><path d="M8 7V5a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2M3 12a24 24 0 0 0 18 0M10 13h4"/>',
  journal: '<path d="M12 6.5C9.8 5.1 6.9 4.6 3.5 5v13.5c3.4-.4 6.3.1 8.5 1.5 2.2-1.4 5.1-1.9 8.5-1.5V5c-3.4-.4-6.3.1-8.5 1.5Z"/><path d="M12 6.5V20"/>',
  agentic_layer: '<path d="m12 3.5 8.5 4.5-8.5 4.5L3.5 8 12 3.5Z"/><path d="m3.5 12 8.5 4.5 8.5-4.5"/><path d="m3.5 16 8.5 4.5 8.5-4.5"/>',
}).map(([key, paths]) => [key, `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths}</svg>`])),
{global_context: SVG_BRAIN, context_graph: SVG_BRAIN});

const AGENT_PANE_DESTINATIONS = {
  context: {role: 'learning-applier', view: 'global_context', label: 'Context'},
  calendar: {role: 'ordubashy', view: 'calendar', label: 'Calendar'},
  journal: {role: 'ordubashy', view: 'journal', label: 'Journal'},
  notes: {role: 'ordubashy', view: 'journal', label: 'Journal'},
};
let agentWorkspaceRequest = null, agentWorkspaceApplied = 'null';
const agentWorkspaceDescriptorRole = (view, role) => view === 'global_context' ? role === 'learning-applier'
  : ['context_graph', 'journal', 'calendar'].includes(view) ? role === 'ordubashy'
  : view === 'project' && agentWorkspaceViews('global', role).includes('project');
function agentWorkspaceLegacyDestination(tab, hash) {
  if (embeddedAgentPane) return null;
  const segments = hash.split('/');
  const [key, parts] = tab === 'learning' ? ['context', ['learning']] : [tab, segments[2] === tab ? segments.slice(3) : []];
  return Object.hasOwn(AGENT_PANE_DESTINATIONS, key) ? {...AGENT_PANE_DESTINATIONS[key], tab: key, route: parts.join('/')} : null;
}
async function agentWorkspaceRedirect(destination) {
  const navigation = workspaceNavigation;
  let agent = null;
  try {
    if (destination.tab === 'context' && destination.route?.startsWith('object/')) {
      await testingModeReady();
      if (!testingModeEnabled()) destination = {...destination, role: 'ordubashy', view: 'context_graph'};
    }
    agent = (await loadGlobalAgentProfiles()).find(candidate => globalRosterAgent(candidate) && (candidate.role?.id || candidate.role_id) === destination.role) || null;
  } catch (_) {}
  if (navigation !== workspaceNavigation) return false;
  if (!agent) {
    state.globalTab = destination.tab;
    renderTab();
    syncWorkspaceNav();
    return false;
  }
  agentWorkspaceRequest = {agentId: agent.agent_id, view: destination.view, route: destination.route || ''};
  history.replaceState({...history.state, agentPane: agentWorkspaceRequest}, '', location.pathname + location.search + '#/global/agents');
  return true;
}
function agentWorkspaceTakeRequest() { const request = agentWorkspaceRequest; agentWorkspaceRequest = null; return request; }
function agentWorkspaceStore(descriptor) {
  if (embeddedAgentPane || location.hash !== '#/global/agents') return;
  const next = {...history.state, agentPane: descriptor};
  if (!descriptor) delete next.agentPane;
  history.replaceState(next, '');
  agentWorkspaceApplied = JSON.stringify(descriptor || null);
}
function agentWorkspaceRehydrate() {
  const descriptor = history.state?.agentPane;
  if (!descriptor || typeof descriptor !== 'object' || location.hash !== '#/global/agents') return null;
  if (descriptor.view === 'tables') { agentWorkspaceStore(null); return null; }
  return ['global_context', 'context_graph', 'project', 'journal', 'calendar'].includes(descriptor.view) ? descriptor : null;
}
function agentWorkspaceViewChanged(p) {
  const descriptor = history.state?.agentPane;
  if (descriptor && (descriptor.agentId !== p.agentId || descriptor.view !== p.view)) agentWorkspaceStore(null);
}
function agentWorkspaceReport(view, patch) {
  const p = _agpad;
  if (!p?.agentId || p.view !== view || !agentWorkspaceDescriptorRole(view, p.workspaceRole)) return;
  const prior = history.state?.agentPane;
  agentWorkspaceStore({...(prior?.agentId === p.agentId && prior.view === view ? prior : {agentId: p.agentId, view}), ...patch});
}
const agentWorkspaceDrawerHost = () => window.frameElement?.dataset.workspaceHost === 'drawer-tables'
  || new URLSearchParams(location.search).get('workspace-host') === 'drawer-tables';
const agentWorkspaceReportParent = (patch, drawerOnly = false) => {
  if (!embeddedAgentPane || !parent || parent === window) return;
  if (agentWorkspaceDrawerHost()) parent.drawerTablesReport?.(window, {...patch, scope: state.scope === 'global' ? 'global' : state.project});
  else if (!drawerOnly) parent.agentWorkspaceReport?.(new URLSearchParams(location.search).get('agent-pane-embed'), patch);
};
window.addEventListener('popstate', async () => {
  if (embeddedAgentPane || state.scope !== 'global' || state.globalTab !== 'agents' || location.hash !== '#/global/agents') return;
  if (JSON.stringify(history.state?.agentPane || null) === agentWorkspaceApplied) return;
  if (await agentWorkspaceCanLeave(_agpad)) renderTab();
});
function agentWorkspaceUnavailable(c, tab) {
  const {label, role} = AGENT_PANE_DESTINATIONS[tab];
  c.innerHTML = `<section class="pane global-content" aria-label="${esc(label)}"><div class="global-eyebrow">Global</div><h1>${esc(label)}</h1>
    <p role="alert">${esc(label)} opens in the ${role === 'ordubashy' ? 'Ordubashy' : 'Learning Applier'} agent pane, and that agent is not available.</p>
    <button type="button" class="btn-line btn-sm" id="agent-pane-retry">Try again</button></section>`;
  $('#agent-pane-retry', c).onclick = () => { globalAgentProfilesRequest = undefined; goGlobalTab(tab); };
}
async function agentWorkspaceEscape({agent, project, table, signoffs}) {
  if (signoffs) return sgAttentionNavigate(null);
  if (agent) return globalAgentsNavigate(agent);
  if (table) return tablesOpen(table.scope === 'global' ? null : table.scope, table.id, table.mode);
  if (!state.projects.some(b => b.slug === project)) { say('This project is no longer available.', {error: true}); return; }
  if (!_agpad?.views.includes('project')) return selectProject(project);
  ls(AGENT_WORKSPACE_PROJECT_KEY, project);
  ls(agentWorkspaceSectionKey(project), 'tasks');
  await agpadSetView(_agpad, 'project');
}

function agentWorkspaceViews(scope, role) {
  if (scope !== 'global') return [];
  if (role === 'learning-applier') return ['global_context', 'context_graph'];
  return role === 'ordubashy' ? ['calendar', 'context_graph', 'journal', 'agentic_layer'] : [];
}
// The view a new visit opens; within a visit the last tab wins (agentpane.js).
function agentWorkspaceDefault(p) {
  if (p.workspaceScope !== 'global') return null;
  return p.workspaceRole === 'ordubashy' ? 'focus' : agentWorkspaceViews(p.workspaceScope, p.workspaceRole)[0] || null;
}

let agentWorkspaceDocument = null;
let agentWorkspacePairedGeneration = 0, agentWorkspacePairedRequest = 0, agentWorkspacePairedFrame = null;
function agentWorkspacePairedValidSource(source) {
  const bounded = value => typeof value === 'string' && value.length > 0 && value.length <= 300;
  return !!source && ['task', 'table', 'reference', 'signoff', 'project'].includes(source.type) && bounded(source.id)
    && (source.project_id == null || bounded(source.project_id));
}
function agentWorkspacePairedCurrent(child) {
  const p = _agpad;
  if (!p || !p.open || p.workspaceRole !== 'ordubashy' || !p.agentId || state.scope !== 'global'
      || state.globalTab !== 'agents' || !['focus', 'explorer', 'work'].includes(p.view) || p.isCurrent?.() === false) return false;
  if (child === window) return (p.view === 'explorer' ? p.explorerMount : p.view === 'work' ? p.workMount : p.focusMount)?.isConnected === true;
  const frame = p.workspaceFrame;
  return !!frame?.isConnected && frame.contentWindow === child && p.el?.contains(frame);
}
async function agentWorkspacePairedRecord(child, source, parentTable = null) {
  if (!agentWorkspacePairedCurrent(child)) return false;
  if (source != null && (!agentWorkspacePairedValidSource(source) || parentTable != null
      && (!agentWorkspacePairedValidSource({...parentTable, type: 'table'}) || parentTable.type !== 'table' || source.type !== 'task'))) return false;
  const previousGeneration = agentWorkspacePairedGeneration, previousFrame = agentWorkspacePairedFrame;
  const generation = agentWorkspacePairedGeneration = ++agentWorkspacePairedRequest;
  agentWorkspacePairedFrame = child === window ? null : child;
  const live = () => generation === agentWorkspacePairedGeneration && agentWorkspacePairedCurrent(child);
  const unpair = () => live() ? agentWorkspacePairedRecord(child, null, null) : false;
  const restore = () => {
    if (agentWorkspacePairedGeneration === generation) { agentWorkspacePairedGeneration = previousGeneration; agentWorkspacePairedFrame = previousFrame; }
  };
  let result;
  if (source == null) result = globalAgentViewActive?.clearPairedSource?.(generation) ?? false;
  else {
    const canonical = {type: source.type, id: source.id, project_id: source.project_id ?? null, label: typeof source.label === 'string' ? source.label.slice(0, 200) : null};
    result = globalAgentViewActive?.selectPairedSource?.(canonical, generation, async () => {
      if (!live()) return false;
      if (typeof child.agentWorkspacePairedUnavailable === 'function') await child.agentWorkspacePairedUnavailable(canonical);
      return unpair();
    }, ref => live() ? child.agentWorkspacePairedReference?.(ref) ?? false : false, unpair) ?? false;
  }
  try {
    const accepted = await result;
    if (accepted === false) restore();
    return accepted;
  } catch (error) { restore(); throw error; }
}
function agentWorkspacePairedDetach(frame) {
  if (!frame || frame !== agentWorkspacePairedFrame) return false;
  agentWorkspacePairedFrame = null;
  const generation = agentWorkspacePairedGeneration = ++agentWorkspacePairedRequest;
  return globalAgentViewActive?.clearPairedSource?.(generation) ?? false;
}
function agentWorkspacePairedBusy() {
  return typeof globalAgentViewActive !== 'undefined' && globalAgentViewActive?.pairedCanLeave?.() === false;
}
window.agentWorkspacePairedRecord = agentWorkspacePairedRecord;
window.agentWorkspacePairedDetach = agentWorkspacePairedDetach;
window.agentWorkspacePairedBusy = agentWorkspacePairedBusy;
function agentWorkspaceLoadDocument() {
  agentWorkspaceDocument ||= fetch('/', {credentials: 'same-origin'}).then(response => {
    if (!response.ok) throw new Error('This pane could not load.');
    return response.text();
  }).catch(error => { agentWorkspaceDocument = null; throw error; });
  return agentWorkspaceDocument;
}

function agentWorkspaceFrame(view, project, section, hint) {
  const frame = document.createElement('iframe');
  const params = new URLSearchParams({'agent-pane-embed': view});
  if (project) params.set('project', project);
  if (section) params.set('section', section);
  if (hint?.route) params.set('route', hint.route);
  if (hint?.host) { params.set('workspace-host', hint.host); frame.dataset.workspaceHost = hint.host; }
  for (const key of ['table', 'mode']) if (hint?.[key]) params.set(key, hint[key]);
  frame.className = 'agent-workspace-frame';
  frame.setAttribute('aria-label', ['project', 'tables'].includes(view) ? `${project === 'global' ? 'Global' : project} · ${section}` : T_VIEW_LABEL[view]);
  // The dashboard refuses to be framed (CSP), so the app shell is written into a same-origin child.
  const load = async () => {
    try {
      const html = await agentWorkspaceLoadDocument();
      if (!frame.isConnected) return false;
      await new Promise(resolve => {
        const child = frame.contentWindow, doc = child.document;
        doc.open();
        child.history.replaceState(null, '', '/?' + params);
        frame.addEventListener('load', () => resolve(child.agentWorkspaceReady), {once: true});
        // defer downloads the scripts concurrently and still runs them in order before load.
        doc.write(html.replace(/<script src="/g, '<script defer src="'));
        doc.close();
      });
      return true;
    } catch (_) {
      if (!frame.isConnected) return false;
      const doc = frame.contentDocument;
      doc.body.innerHTML = '<p role="alert"></p><button type="button">Try again</button>';
      doc.querySelector('p').textContent = 'Could not load this.';
      doc.querySelector('button').onclick = () => { frame.workspaceReady = load(); };
      return false;
    }
  };
  frame.workspaceReady = load();
  return frame;
}

function agentWorkspaceMount(p, view) {
  if (!agentWorkspaceViews(p.workspaceScope, p.workspaceRole).includes(view)) return false;
  const body = $('#agpad-body', p.el);
  body.classList.add('agent-workspace-body');
  const hint = agentWorkspaceRequest?.view === view && agentWorkspaceRequest.agentId === p.agentId ? agentWorkspaceRequest : null;
  const native = (cls, mount) => {
    const host = document.createElement('div');
    host.className = cls;
    body.replaceChildren(host);
    return mount(host, () => _agpad === p && p.view === view && host.isConnected);
  };
  const disposing = (cls, mount) => native(cls, (host, isCurrent) => {
    const dispose = mount(host, isCurrent);
    p.workspaceDispose = () => { dispose(); host.remove(); };
  });
  const flushing = (cls, key, mount) => native(cls, (host, isCurrent) => {
    const mounted = p[key] = mount(host, isCurrent);
    p.workspaceDispose = () => { mounted.dispose(); p[key] = null; host.remove(); };
  });
  if (view === 'calendar') disposing('agent-calendar-host', (host, isCurrent) => calendarMount(host, {isCurrent}));
  else if (view === 'context_graph') disposing('cbrain-host', (host, isCurrent) => {
    const linked = hint || history.state?.agentPane;
    let ref = linked?.view === view && linked.agentId === p.agentId && linked.route?.startsWith('object/') ? linked.route.slice('object/'.length) : '';
    try { ref = decodeURIComponent(ref); } catch (_) {}
    return contextBrainMount(host, {ref, isCurrent});
  });
  else if (view === 'agentic_layer') flushing('agent-layer-host', 'agenticLayerMount', (host, isCurrent) => agenticLayerMount(host, {isCurrent}));
  else if (view === 'journal') flushing('agent-journal-host', 'journalMount', (host, isCurrent) => journalMount(host, {scope: '/root', isCurrent}));
  else if (view !== 'project') {
    const frame = agentWorkspaceFrame(view, undefined, undefined, hint);
    body.replaceChildren(frame);
    p.workspaceFrame = frame;
    p.workspaceDispose = () => { frame.remove(); p.workspaceFrame = null; };
  } else {
    const projects = workspaceProjects(), wanted = hint?.scope || ls(AGENT_WORKSPACE_PROJECT_KEY);
    let project = wanted === 'global' || projects.some(b => b.slug === wanted) ? wanted : 'global';
    if (hint?.scope && project !== hint.scope) hint.table = '';
    const offered = () => agentWorkspaceSections(project, true);
    let section = hint?.section === 'tables' && offered().some(([key]) => key === 'tables') ? 'tables' : agentWorkspaceSection(project, undefined, p.workspaceRole);
    body.innerHTML = `<section class="agent-project-workspace" aria-label="Project management">
    <div class="agent-project-controls"><nav class="agent-project-sections" aria-label="Project sections"></nav></div>
    <div class="agent-project-screen"></div></section>`;
    const picker = document.createElement('label'), head = $('.thead', p.el);
    picker.className = 'agent-project-picker';
    picker.innerHTML = `<select aria-label="Choose project"><option value="global">Global</option>${workspaceProjectTree(projects).map(({project: b}) => `<option value="${esc(b.slug)}">${esc(workspaceProjectPath(b))}</option>`).join('')}</select>`;
    head.classList.add('agent-project-head');
    head.append(picker);
    const select = $('select', picker), screen = $('.agent-project-screen', body), nav = $('.agent-project-sections', body);
    const paint = async () => {
      select.value = project;
      const icons = {overview: GLOBAL_ICONS.globe, costs: GLOBAL_ICONS.costs, context: SVG_BRAIN, tables: GLOBAL_ICONS.tables, progress: GLOBAL_ICONS.analytics, tasks: T_VIEW_ICON.tasks};
      nav.innerHTML = offered().map(([key, label]) => `<button type="button" data-workspace-section="${key}" aria-label="${label}" aria-pressed="${key === section}">${icons[key]}</button>`).join('');
      if (p.workspaceFrame) {
        const frame = p.workspaceFrame;
        if (!await frame.workspaceReady || !frame.isConnected) return;
        frame.setAttribute('aria-label', `${project === 'global' ? 'Global' : project} · ${section}`);
        await frame.contentWindow.agentWorkspaceNavigateEmbedded(view, project, section);
      } else {
        p.workspaceFrame = agentWorkspaceFrame(view, project, section, hint);
        screen.replaceChildren(p.workspaceFrame);
      }
    };
    let changing = false;
    const change = async (nextProject, nextSection) => {
      if (changing) { select.value = project; return; }
      changing = true;
      try {
        if (!await p.workspaceFrame.workspaceReady || !await agentWorkspaceCanLeave(p) || _agpad !== p || p.view !== view) { select.value = project; return; }
        project = nextProject;
        section = nextSection;
        ls(AGENT_WORKSPACE_PROJECT_KEY, project);
        if (section === 'tables') agentWorkspaceReport('project', {section: 'tables', scope: project, table: '', mode: ''});
        else if (history.state?.agentPane?.view === 'project') agentWorkspaceStore(null);
        ls(agentWorkspaceSectionKey(project), section);
        await paint();
      } finally { changing = false; }
    };
    select.onchange = () => change(select.value, agentWorkspaceSection(select.value, undefined, p.workspaceRole));
    nav.onclick = event => {
      const button = event.target.closest('[data-workspace-section]');
      if (button && button.dataset.workspaceSection !== section) change(project, button.dataset.workspaceSection);
    };
    p.workspaceDispose = () => { picker.remove(); head.classList.remove('agent-project-head'); p.workspaceFrame?.remove(); p.workspaceFrame = null; };
    paint();
    if (section === 'tables') agentWorkspaceReport('project', {section: 'tables', scope: project, ...(hint ? {table: hint.table || '', mode: hint.mode || ''} : {})});
  }
  return true;
}

async function agentWorkspaceCanLeave(p) {
  if (typeof settingsCanLeave === 'function' && !await settingsCanLeave()) return false;
  if ((p?.view === 'focus' || p?.view === 'explorer' || p?.view === 'work' || p?.workspaceFrame) && typeof agentWorkspacePairedBusy === 'function' && agentWorkspacePairedBusy()) {
    say(typeof PAIRED_THREAD_BUSY === 'string' ? PAIRED_THREAD_BUSY : 'Wait for the message to send, or save the signoff, before leaving this thread.', {at: p.el, error: true});
    return false;
  }
  if (p?.view === 'focus' && !await agpadFocusCanLeave(p)) return false;
  if (p?.view === 'explorer' && p.explorerCanLeave && !await p.explorerCanLeave()) return false;
  if (p?.view === 'work' && p.workCanLeave && !await p.workCanLeave()) return false;
  if (p?.journalMount) return p.journalMount.flush();
  if (p?.agenticLayerMount) return p.agenticLayerMount.canLeave();
  const child = p?.workspaceFrame?.contentWindow;
  return child?.agentWorkspaceLeaveEmbedded ? child.agentWorkspaceLeaveEmbedded() : true;
}
async function agentWorkspaceLeaveEmbedded() {
  if (!await ntFlush()) return false;
  if (_jState && (_jState.dirty || _jState.saving)) { await jSave(); if (_jState.dirty || _jState.saving) return false; }
  const pending = new Event('beforeunload', {cancelable: true});
  window.dispatchEvent(pending);
  if (!pending.defaultPrevented) return true;
  if (!confirm('This pane has unsaved edits. Discard them and leave?')) return false;
  _dataDrafts.clear();
  return true;
}

async function agentWorkspaceBootEmbedded() {
  document.body.classList.add('agent-pane-embedded');
  const params = new URLSearchParams(location.search), view = params.get('agent-pane-embed');
  const c = $('#content');
  c.innerHTML = '<p class="muted" role="status">Loading…</p>';
  try {
    if (view === 'global_context' && !testingModeEnabled()) {
      await testingModeReady();
      if (!testingModeEnabled()) {
        c.innerHTML = `<section class="overseer-coming-soon overseer-coming-soon-embed" aria-label="Overseer" aria-live="polite">
    <div class="overseer-coming-soon-box">
      <h2>Overseer</h2>
      <p class="overseer-coming-soon-description">Overseer will be managing the agentic layer, tailoring Qorqbot for you on the lowest level.</p>
      <p class="overseer-coming-soon-hint">Available in testing mode only</p>
      ${testingModeFailed() ? `<p class="overseer-coming-soon-error" role="alert">${esc(testingModeMessage())}</p>` : ''}
    </div>
  </section>`;
        return;
      }
    }
    const snapshot = window.parent !== window && window.parent.agentWorkspaceSnapshot?.();
    if (snapshot) { state.projects = snapshot.projects; state.session = snapshot.session; }
    else state.projects = await api('/project');
    await loadSession();
    const project = params.get('project') || 'global';
    document.addEventListener('click', event => {
      const link = event.target.closest?.('a[href^="#/"]');
      if (link && !event.defaultPrevented && event.button === 0 && !(event.ctrlKey || event.metaKey || event.shiftKey)) { event.preventDefault(); routeTo(link.getAttribute('href')); }
    });
    await agentWorkspaceNavigateEmbedded(view, project, agentWorkspaceSection(project, params.get('section')), params.get('route') || '');
    if (embeddedTablesView() && ['table', 'mode'].some(key => params.get(key))) await tablesOpen(project === 'global' ? null : project, params.get('table'), params.get('mode') || 'tables');
    connectEvents();
  } catch (_) {
    c.innerHTML = '<p role="alert">Could not load this.</p><button type="button" class="btn-line btn-sm" data-embed-retry>Try again</button>';
    $('[data-embed-retry]', c).onclick = agentWorkspaceBootEmbedded;
  }
}

async function agentWorkspaceNavigateEmbedded(view, project = 'global', section, route = '') {
  if (project !== 'global' && !state.projects.some(b => b.slug === project)) throw new Error('This project is unavailable.');
  if (view !== 'tables') section = agentWorkspaceSection(project, section);
  const tables = view === 'tables' || (view === 'project' && section === 'tables');
  state.scope = !['project', 'tables'].includes(view) || project === 'global' ? 'global' : 'project';
  state.project = state.scope === 'global' ? null : project;
  state.ctx = tables && state.scope === 'project' ? '_tables' : null;
  let hash = '#' + project;
  if (tables) {
    state.tab = 'context';
    state.globalTab = 'tables';
    if (state.scope === 'global') hash = '#/global/tables';
  } else if (state.scope === 'project') state.tab = section === 'tasks' ? 'tasks' : 'progress';
  else {
    state.globalTab = view === 'journal' ? 'journal' : view === 'project' ? section : 'context';
    hash = '#/global/' + state.globalTab + (view === 'global_context' ? '/' + (route || 'graph') : '');
  }
  const params = new URLSearchParams({'agent-pane-embed': view, project, section: section || ''});
  if (agentWorkspaceDrawerHost()) params.set('workspace-host', 'drawer-tables');
  history.replaceState(null, '', location.pathname + '?' + params + hash);
  renderedGlobalHash = hash;
  renderTab();
}

function agentWorkspaceRenderEmbedded(c) {
  if (!agentWorkspaceEmbedded()) return false;
  const view = new URLSearchParams(location.search).get('agent-pane-embed');
  if (view === 'journal') {
    tView = 'notes';
    c.innerHTML = '<section id="tbody" class="tbody nt" aria-label="Journal"></section>';
    tPaintNotes();
  } else if (state.scope === 'project' && state.tab === 'progress') renderProjectProgress(c);
  else if (embeddedTablesView()) {
    if (state.scope === 'project') { c.innerHTML = '<div id="ctxembedded"></div>'; renderTables($('#ctxembedded', c)); }
    else renderTables(c);
  } else if (state.scope === 'global' && view === 'project' && state.globalTab === 'overview') {
    c.innerHTML = `<section class="pane global-content" aria-label="Overview"><header class="global-heading-row"><h1>Projects</h1></header>${state.projects.length ? '' : '<p class="muted" data-no-projects>No projects yet. Ask Ordubashy to create one.</p>'}<div id="global-progress"></div></section>`;
    globalProgressMount($('#global-progress', c));
  } else return false;
  return true;
}

function agentWorkspaceShellStart() {
  document.body.classList.add('agent-workspace-app');
  $('#workspace-back button').onclick = () => selectGlobal('agents');
  window.addEventListener('beforeunload', event => {
    const warn = () => { event.preventDefault(); event.returnValue = ''; };
    if (_agpad?.agenticLayerMount?.dirty()) return warn();
    const child = _agpad?.workspaceFrame?.contentWindow;
    if (!child) return;
    const pending = new Event('beforeunload', {cancelable: true});
    child.dispatchEvent(pending);
    if (pending.defaultPrevented) warn();
  });
}

async function agentJournalOpen(id) {
  if (embeddedAgentPane) return parent.agentJournalOpen(id);
  if (typeof testingModeEnabled === 'function' && !testingModeEnabled()) return;
  await selectGlobal('journal');
  const mount = _agpad?.journalMount;
  if (!mount || _agpad?.view !== 'journal' || !mount.root.isConnected) return;
  await mount.fetch();
  if (_agpad?.journalMount === mount && mount.root.isConnected) await mount.select(id);
}

async function agentFilePreviewOpen(reference) {
  if (embeddedAgentPane) return parent.agentFilePreviewOpen(reference);
  const target = chatViewReferenceTarget(reference?.href);
  if (!target || !(target.image || target.viewer && target.url.pathname === '/files/view')) return false;
  try {
    const session = await window.focusExpansion.open({title: reference.title || 'File', mount(host, session) {
      const reader = document.createElement('section');
      reader.className = 'agent-file-preview';
      const open = document.createElement('a');
      Object.assign(open, {href: target.url.href, target: '_blank', rel: 'noopener noreferrer', textContent: 'Open in new tab'});
      session.addHeaderAction(open);
      const content = document.createElement('div');
      content.className = 'agent-file-preview-content';
      reader.append(content);
      const media = document.createElement(target.image ? 'img' : 'iframe');
      media.referrerPolicy = 'no-referrer';
      if (target.image) {
        media.alt = reference.title || 'Image';
        media.decoding = 'async';
        media.src = target.viewer ? `/api/root/files/image${target.url.search}` : target.url.href;
        media.onerror = () => { if (session.isCurrent()) content.textContent = 'This image could not be displayed.'; };
      } else {
        media.setAttribute('aria-label', (reference.title || 'File') + ' preview');
        media.src = target.url.href;
      }
      content.append(media);
      host.append(reader);
      const back = host.closest('.agsplit')?.phoneOpenWork?.();
      if (back) {
        const close = host.closest('.agfocus-surface').querySelector('[data-surface-close]'), left = () => { void session.close(); };
        // Capture: Close's own handler disposes this listener before a later one would run.
        close?.addEventListener('click', back, true);
        window.addEventListener('popstate', left);
        session.onDispose(() => { close?.removeEventListener('click', back, true); window.removeEventListener('popstate', left); });
      }
      return () => { media.onerror = null; if (media.tagName === 'IFRAME') media.src = 'about:blank'; media.remove(); reader.remove(); };
    }});
    return !!session;
  } catch (_) { say('Could not open the file preview.', {error: true}); return false; }
}

// Exact record links: every record, a Task included, opens in Ordubashy's Focus record workspace.
async function agentOpenRecordReference(ref) {
  if (embeddedAgentPane) return parent.agentOpenRecordReference(ref);
  const agent = (await loadGlobalAgentProfiles()).find(a => globalRosterAgent(a) && a.role?.id === 'ordubashy');
  if (!agent) { say('Ordubashy is not available, so this cannot be opened.', {error: true}); return false; }
  if (state.scope !== 'global' || state.globalTab !== 'agents') await selectGlobal('agents');
  if (!await globalAgentsNavigate(agent.agent_id, {view: 'focus'})) return false;
  const pane = _agpad;
  if (pane?.agentId !== agent.agent_id || pane.view !== 'focus') return false;
  return agfocusOpenRecord(pane, ref);
}
