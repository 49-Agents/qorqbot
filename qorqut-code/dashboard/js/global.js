const GLOBAL_PAGES = {
  agents: { title: 'Agents' },
  costs: { title: 'Costs' },
  context: { title: 'Context', pane: true },
  tables: { title: 'Tables', pane: true },
  calendar: { title: 'Calendar', pane: true },
  settings: { title: 'Settings' },
};
// Reuse the actual project navigation and drawer glyphs.
const GLOBAL_ICONS = {
  fleet: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${AICONS['share-2']}</svg>`,
  notes: T_VIEW_ICON.notes,
  globe: LN_SCOPE_BY_KEY.global.ico,
  costs: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${AICONS.calculator}</svg>`,
  tables: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${AICONS.database}</svg>`,
  analytics: NAV_PROGRESS_ICON,
  settings: NAV_SETTINGS_ICON,
};
function syncWorkspaceNav() {
  $('#workspace-back').hidden = embeddedAgentPane || state.scope === 'global' && state.globalTab === 'agents';
  $('#toasts').hidden = false;
}
async function selectGlobal(tab = ls('global-tab') || 'agents') {
  const navigation = ++workspaceNavigation;
  if (state.scope !== 'global') {
    if (typeof agentWorkspaceCanLeave === 'function' && !await agentWorkspaceCanLeave(_agpad)) return;
    if (!await ntFlush()) return;
    const unsaved = () => _jState.dirty || _jState.saving;
    if (_jState && unsaved()) {
      await jSave();
      if (unsaved()) return;
    }
    if (navigation !== workspaceNavigation) return;
    jClearTimers(); clearTimeout(_ctxTimer);
    Object.assign(state, {scope: 'global', project: null, ctx: null});
    clearEtagCache();
    tGen++;
    state.tasks = [];
  }
  return goGlobalTab(tab);
}
async function goGlobalTab(tab) {
  if (embeddedAgentPane && tab === 'agents') return window.parent.agentsOpen();
  if (state.scope !== 'global') return;
  if (typeof agentWorkspaceCanLeave === 'function' && !await agentWorkspaceCanLeave(_agpad)) return;
  const pane = agentWorkspaceLegacyDestination(tab, location.hash);
  if (pane) {
    if (!await agentWorkspaceRedirect(pane)) return;
    tab = 'agents';
  }
  if (tab === 'learning') {
    location.hash = '/global/context/learning';
    tab = 'context';
  }
  if (!embeddedAgentPane && ['routines', 'signoffs', 'costs', 'tables'].includes(tab)) tab = 'agents';
  const navigation = ++workspaceNavigation;
  if (['notes', 'globalNotes', 'projectNotes'].includes(tView) && !await ntFlush()) return;
  if (navigation !== workspaceNavigation) return;
  state.globalTab = Object.hasOwn(GLOBAL_PAGES, tab) ? tab : 'agents';
  ls('global-tab', state.globalTab);
  if (!(state.globalTab === 'context' && location.hash.startsWith('#/global/context/'))) location.hash = `/global/${state.globalTab}`;
  renderedGlobalHash = location.hash;
  ls('workspace-route', location.hash);
  await renderTab(); syncWorkspaceNav();
}
function renderGlobalContext(c) {
  const route = location.hash.split('/')[3] || 'graph';
  const selected = ['graph', 'people', 'object', 'learning', 'library'].includes(route) ? route : 'graph';
  const current = selected === 'object' ? 'graph' : selected;
  const base = ['graph', 'people', 'object'].includes(selected), graph = selected === 'graph';
  const items = [['graph', 'Graph', GLOBAL_ICONS.fleet], ['people', 'People', SVG_PEOPLE], ['learning', 'Learning', SVG_BRAIN], ['library', 'Filed context', GLOBAL_ICONS.notes]]
    .map(([key, label, icon]) => `<button type="button" class="item bt ${current === key ? 'on' : ''}" data-global-context="${key}" aria-label="${label}" ${current === key ? 'aria-current="page"' : ''}><div class="nm">${icon}<span class="tt">${label}</span></div></button>`).join('');
  const view = base ? `global-context-base-view${graph ? ' global-context-graph-view' : ''}` : 'global-learning';
  c.innerHTML = `<div class="ctxwrap global-context"><div class="split ctxsplit ${graph ? 'global-context-graph-route' : ''}">
    <nav class="listcol ctxtree" aria-label="Global Context"><div class="crows">
      ${items}

    </div></nav><div class="pane ctxview ${view}" id="ctxview"></div></div></div>`;
  for (const button of c.querySelectorAll('[data-global-context]'))
    button.onclick = () => { routeTo('/global/context/' + button.dataset.globalContext); };
  if (selected === 'library') return renderGlobalLibrary($('#ctxview', c));
  return base ? renderGlobalContextBase($('#ctxview', c), selected) : openLearning();
}

const GLOBAL_LIBRARY_KINDS = [['context_note', 'Materials'], ['context_topic', 'Topics'], ['context_person', 'People'], ['context_upload', 'Uploads'], ['context_dump', 'Dumps']];
let globalLibraryKind = 'context_note';
function renderGlobalLibrary(c) {
  const hash = location.hash, scope = {kind: 'root'};
  const live = () => c.isConnected && state.scope === 'global' && state.globalTab === 'context' && location.hash === hash;
  let id = '';
  try { id = decodeURIComponent(hash.split('/')[4] || ''); } catch (_) { id = '!'; }
  if (id) return srcMountSource(c, scope, id, {live, crumbs: `<div class="crumbs"><a href="#/global/context/library">Filed context</a><span class="sep">›</span><span class="cur">Source</span></div>`});
  const options = GLOBAL_LIBRARY_KINDS.map(([kind, label]) => `<option value="${kind}" ${kind === globalLibraryKind ? 'selected' : ''}>${label}</option>`).join('');
  c.innerHTML = `<div class="global-library"><div class="th"><h2>Filed context</h2><span class="sp"></span>
    <select class="inp" aria-label="Context type">${options}</select></div>
    <div class="global-library-list"></div></div>`;
  const select = c.querySelector('select'), host = c.querySelector('.global-library-list');
  const open = docId => { routeTo(`/global/context/library/${encodeURIComponent(docId)}`); };
  const mount = () => {
    const kind = globalLibraryKind = select.value;
    const [, label] = GLOBAL_LIBRARY_KINDS.find(([value]) => value === kind);
    srcMountList(host, scope, [{kind, label}], {live, open});
  };
  select.onchange = mount;
  mount();
}
function renderGlobal(c) {
  const tab = state.globalTab;
  if (!embeddedAgentPane && GLOBAL_PAGES[tab]?.pane) return agentWorkspaceUnavailable(c, tab);
  if (tab === 'context') return renderGlobalContext(c);
  if (state.globalTab === 'settings') return renderSettings(c);
  if (tab === 'costs') return renderGlobalCosts(c);
  return tab === 'tables' ? renderTables(c) : renderGlobalAgents(c);
}
let renderedGlobalHash = '';
window.addEventListener('hashchange', () => {
  const {hash} = location, legacy = ovLegacy(hash);
  if (legacy !== undefined) return void ovOpenLegacy(legacy);
  const global = hash.startsWith('#/global');
  const isProject = slug => state.projects.some(b => b.slug === slug);
  if (global || (hash.startsWith('#') && isProject(hash.slice(1)))) ls('workspace-route', hash);
  if (!global) {
    const slug = hash.slice(1);
    if (slug !== state.project && isProject(slug)) selectProject(slug);
    return;
  }
  const tab = hash.split('/')[2] || 'agents';
  if (state.scope !== 'global' || state.globalTab !== tab || (!embeddedAgentPane && AGENT_PANE_DESTINATIONS[tab])) selectGlobal(tab);
  else if (['overview', 'context'].includes(tab) && renderedGlobalHash !== hash) { renderedGlobalHash = hash; renderTab(); }
});
