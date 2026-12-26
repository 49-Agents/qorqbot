function ovLegacy(hash) {
  if (embeddedAgentPane) return undefined;
  const [root, section, page] = String(hash || '').split('?')[0].split('/');
  if (root !== '#' || section !== 'global') return undefined;
  if (page === 'notes' || page === 'journal') return {view: 'journal'};
  if (page === 'calendar') return {view: 'calendar'};
  if (['overview', 'charts', 'tables', 'costs', 'fleet', 'reports', 'routines', 'signoffs'].includes(page)) return {view: null};
}
function ovClearDescriptor() {
  if (embeddedAgentPane) return;
  const url = new URL(location.href);
  for (const key of ['drawer', 'table_scope', 'table_id', 'table_mode']) url.searchParams.delete(key);
  if (url.search !== location.search) history.replaceState(history.state, '', url.pathname + url.search + url.hash);
}
function ovInitialView() {
  const drawer = new URLSearchParams(location.search).get('drawer');
  ovClearDescriptor();
  if ((drawer === 'notes' || drawer === 'journal') && !embeddedAgentPane)
    history.replaceState(history.state, '', location.pathname + location.search + '#/global/notes');
  return null;
}
async function ovOpenLegacy(legacy) {
  ovClearDescriptor();
  const {view} = legacy;
  if (view === 'journal' || view === 'calendar') return selectGlobal(view);
  history.replaceState(history.state, '', location.pathname + location.search + '#/global/agents');
  return selectGlobal('agents');
}
