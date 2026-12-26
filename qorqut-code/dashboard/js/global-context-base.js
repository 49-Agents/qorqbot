let globalContextBaseGeneration = 0;
const globalContextObjectRoute = ref => `#/global/context/object/${encodeURIComponent(ref)}`;

function globalContextNav(route) {
  return {open: ref => { routeTo(globalContextObjectRoute(ref)); }, go: page => { routeTo(`#/global/context/${page}`); },
    current: () => state.scope === 'global' && state.globalTab === 'context' && location.hash === route,
    crumbs: [{label: 'Global Graph', go: 'graph'}], homeLabel: 'Global Context', backLabel: 'Back to Graph'};
}

function renderGlobalContextBase(host, page) {
  pubMountGeneration++;
  const hash = location.hash, [, , , route, encoded = ''] = hash.split('/');
  if (route === 'people') return renderGlobalContextPeople(host);
  globalContextBaseGeneration++;
  const nav = globalContextNav(hash), scope = {kind: 'root'};
  if (route !== 'object') {
    pubMountGraph(host, scope, nav, {storageKey: 'ctxgraph:published:v1:global', caption: 'Global context'});
    return;
  }
  let ref;
  try { ref = decodeURIComponent(encoded); }
  catch (_) {
    host.innerHTML = `<section class="global-context-base"><div class="empty global-context-route-error" role="alert">This record is not available.</div><button type="button" class="btn-line btn-sm">Back to Graph</button></section>`;
    host.querySelector('button').onclick = () => nav.go('graph');
    return;
  }
  pubMountObject(host, scope, ref, nav);
}

function renderGlobalContextPeople(host) {
  const generation = ++globalContextBaseGeneration, nav = globalContextNav(location.hash), signal = pageReads.signal;
  host.innerHTML = `<section class="global-context-base global-context-people"><header class="global-context-base-head"><h2>People</h2></header>
    <div class="global-context-people-tools"><span class="global-context-base-status" role="status">Loading people…</span><input type="search" aria-label="Search Global people" placeholder="Search people…" autocomplete="off"></div>
    <div class="global-context-people-list"></div></section>`;
  const [status, search, list] = ['.global-context-base-status', 'input[type=search]', '.global-context-people-list'].map(selector => host.querySelector(selector));
  const current = () => generation === globalContextBaseGeneration && host.isConnected && !signal.aborted && nav.current();
  let people = [];
  const card = item => {
    const about = item.summary || item.definition;
    return `<button type="button" class="global-context-person" data-ref="${esc(item.ref)}">
      <span class="global-context-person-icon" aria-hidden="true">${SVG_PEOPLE}</span><span class="global-context-person-text"><strong>${esc(item.name)}</strong>
      ${item.role || item.org ? `<small>${esc([item.role, item.org].filter(Boolean).join(' · '))}</small>` : ''}
      ${about ? `<span>${esc(cap(about, 160))}</span>` : ''}</span></button>`;
  };
  const paint = () => {
    if (!current()) return;
    const query = search.value.trim().toLocaleLowerCase();
    const matches = people.filter(item => ['name', 'summary', 'definition', 'role', 'org'].map(key => item[key] || '').join(' ').toLocaleLowerCase().includes(query));
    status.textContent = query ? `${matches.length} of ${people.length} people` : `${people.length} people`;
    list.innerHTML = matches.length ? `<div class="global-context-people-cards">${matches.map(card).join('')}</div>`
      : `<div class="empty">${people.length ? 'No people match this search.' : 'No people in Global context yet.'}</div>`;
    list.querySelectorAll('[data-ref]').forEach(button => button.onclick = () => nav.open(button.dataset.ref));
  };
  async function load() {
    status.textContent = 'Loading people…';
    list.replaceChildren();
    try {
      const found = await ctxReadFindAll({kind: 'root'}, '', signal);
      if (!current()) return;
      people = found.items.map(pubPerson).filter(Boolean);
      paint();
    } catch (_) {
      if (!current()) return;
      status.textContent = '';
      list.replaceChildren(stateBlock('failed', 'Could not load people.', {run: load}));
    }
  }
  search.oninput = paint;
  load();
}
