function agbrowserPath(agentId) { return `/root/agents/${encodeURIComponent(agentId)}/browser-surfaces`; }
function agbrowserSelectionKey(agentId) { return `agpad:browser:${agentId}`; }

function agbrowserSurface(value, kind) {
  if (!value || typeof value !== 'object' || value.kind !== kind) return null;
  const {id, label} = value;
  const url = typeof id === 'string' && id && agfocusURL(value.viewer_url);
  if (!url) return null;
  const sized = [value.width, value.height].every(n => Number.isSafeInteger(n) && n > 0 && n <= 32768);
  return {id, label: typeof label === 'string' && label ? label : id, url, width: sized ? value.width : null, height: sized ? value.height : null};
}

function agbrowserSurfaces(p, force = false) {
  const {agentId} = p;
  if (!agentId) return Promise.reject(new Error('This agent has no registered identity.'));
  if (!force && p.surfaces) return Promise.resolve(p.surfaces);
  if (!force && p.surfacesPending) return p.surfacesPending;
  const pending = p.surfacesPending = api(agbrowserPath(agentId)).then(data => {
    if (!data || data.agent_id !== agentId || !Array.isArray(data.browsers)) throw new Error('The browser configuration did not match this agent.');
    return {agentId, configured: data.configured === true,
      browsers: data.browsers.map(item => agbrowserSurface(item, 'browser')).filter(Boolean), desktop: agbrowserSurface(data.desktop, 'desktop')};
  });
  return pending.then(surfaces => {
    if (p.surfacesPending === pending && p.agentId === agentId) p.surfaces = surfaces;
    return surfaces;
  }).finally(() => { if (p.surfacesPending === pending) p.surfacesPending = null; });
}

function agbrowserDiscover(p) {
  if (!p.agentId || p.workspaceScope !== 'global') return;
  const sync = () => { if (_agpad === p) { agpadWorkspaceViewsSync(p); p.focusSurfaces?.paint?.(); } };
  agbrowserSurfaces(p).then(sync).catch(() => {});
  if (typeof aglivePath !== 'function') return;
  api(aglivePath(p.agentId)).then(coreData).then(() => true, error => error?.code === 'browser_not_ready')
    .then(built => { if (built) { p.liveBrowser = true; sync(); } });
}

function agbrowserTab(p) { return p.workspaceScope === 'global' && !!(p.browserRequested || p.surfaces?.browsers.length || p.liveBrowser); }

const AGBROWSER_ICON_RECONNECT = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 11a8 8 0 0 0-14.5-4.4L4 8.5M4 4v4.5h4.5M4 13a8 8 0 0 0 14.5 4.4l1.5-1.9M20 20v-4.5h-4.5"/></svg>';
const AGBROWSER_ICON_MAIL = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="m3.5 7 8.5 6 8.5-6"/></svg>';
const agbrowserIcon = name => (typeof T_VIEW_ICON === 'object' && T_VIEW_ICON[name]) || '';

function agbrowserToggle(label, items) {
  return `<div class="agbrowser-switch" role="group" aria-label="${esc(label)}">${items.map(item =>
    `<button type="button" class="quiet agbrowser-seg${item.named ? ' agbrowser-named' : ''}" ${item.attr}="${esc(item.value)}" aria-pressed="${item.pressed}" aria-label="${esc(item.label)}">${item.icon}${item.named ? `<span class="agbrowser-seg-name">${esc(item.label)}</span>` : ''}</button>`).join('')}</div>`;
}

function agbrowserSurfaceIcon(p, surface) {
  const owner = p.workspaceRole === 'ordubashy';
  if (owner && surface.id === 'ordubashy-browser') return identityAvatar('agent', surface.label, {role: {id: 'ordubashy'}});
  return !owner && /outlook|mail/i.test(`${surface.id} ${surface.label}`) ? AGBROWSER_ICON_MAIL : agbrowserIcon('browser');
}

function agbrowserModeToggle(p, mode) {
  if (p.workspaceRole !== 'ordubashy') return '';
  return agbrowserToggle('View', ['Browser', 'Desktop'].map(label => {
    const value = label.toLowerCase();
    return {attr: 'data-agent-mode', value, label, icon: agbrowserIcon(value), pressed: mode === value};
  }));
}

function agbrowserReconnectButton(attr) {
  return `<button type="button" class="quiet agbrowser-reconnect" ${attr} aria-label="Reconnect">${AGBROWSER_ICON_RECONNECT}</button>`;
}

function agbrowserWireMode(p, host) {
  for (const button of host.querySelectorAll('[data-agent-mode]')) button.onclick = () => {
    if (button.getAttribute('aria-pressed') !== 'true') agpadSetView(p, button.dataset.agentMode);
  };
}

function agbrowserStatus(p, body, message, role = 'status', retry = null, ctx = null) {
  const bar = ctx ? '' : agbrowserModeToggle(p, 'browser') + (retry ? `<span class="agbrowser-actions">${agbrowserReconnectButton('data-browser-reconnect')}</span>` : '');
  body.innerHTML = `<section class="agfocus-desktop-view agbrowser">${bar ? `<div class="agbrowser-bar">${bar}</div>` : ''}<p class="${role === 'alert' ? 'ferr' : 'muted'}" role="${role}">${esc(message)}</p></section>`;
  const button = $('[data-browser-reconnect]', body);
  if (button && retry) button.onclick = retry;
  agbrowserWireMode(p, body);
}

function agbrowserFrame(p, host, surface, fit, ctx = null) {
  p.browserFrameDispose?.();
  const frame = document.createElement('iframe');
  frame.className = 'agfocus-reference-frame agfocus-desktop-frame agbrowser-frame';
  frame.setAttribute('aria-label', `${surface.label} browser`);
  frame.referrerPolicy = 'no-referrer';
  frame.setAttribute('allow', 'clipboard-read; clipboard-write; fullscreen');
  frame.dataset.surface = surface.id;
  $('.agbrowser-stage', host).replaceChildren(frame);
  const display = agfocusDesktopURL(surface.url);
  frame.src = display.url;
  const disposers = [];
  fit({host, minHeight: ctx?.minHeight, onDispose: fn => disposers.push(fn)},
    {width: surface.width || display.width, height: surface.height || display.height});
  p.browserFrameDispose = () => {
    p.browserFrameDispose = null;
    disposers.splice(0).forEach(fn => fn());
    frame.src = 'about:blank';
    frame.remove();
  };
}

function agbrowserShow(p, body, surfaces, selected, ctx = null) {
  const {browsers} = surfaces;
  const picker = browsers.length > 1 ? agbrowserToggle('Browser', browsers.map(item => ({attr: 'data-browser-surface', value: item.id, label: item.label, icon: agbrowserSurfaceIcon(p, item), named: true, pressed: false}))) : '';
  const bar = ctx ? picker && `<div class="agfocus-desktop-help agbrowser-bar">${picker}</div>`
    : `<div class="agfocus-desktop-help agbrowser-bar">${agbrowserModeToggle(p, 'browser')}${picker}<span class="agbrowser-actions">${agbrowserReconnectButton('data-browser-reconnect')}</span></div>`;
  body.innerHTML = `<section class="agfocus-desktop-view agbrowser">${bar}<div class="agbrowser-stage"></div></section>`;
  const host = $('.agbrowser', body);
  const buttons = () => host.querySelectorAll('[data-browser-surface]');
  const choose = surface => {
    for (const button of buttons()) button.setAttribute('aria-pressed', String(button.dataset.browserSurface === surface.id));
    ls(agbrowserSelectionKey(surfaces.agentId), surface.id);
    agbrowserFrame(p, host, surface, agfocusDesktopFrameFit, ctx);
  };
  for (const button of buttons()) button.onclick = () => {
    const surface = browsers.find(item => item.id === button.dataset.browserSurface);
    if (surface && button.getAttribute('aria-pressed') !== 'true') choose(surface);
  };
  const reconnect = $('[data-browser-reconnect]', host);
  if (reconnect) reconnect.onclick = () => agbrowserMount(p, true, ctx);
  agbrowserWireMode(p, host);
  choose(selected);
}

// ctx is a Focus surface's mount context; without one the pane body is the host.
async function agbrowserMount(p, reconnect = false, ctx = null) {
  const body = ctx ? ctx.host : $('#agpad-body', p.el);
  if (!body) return;
  ctx?.reset();
  p.browserFrameDispose?.();
  const request = p.browserRequest = (p.browserRequest || 0) + 1;
  const tab = agbrowserTakeTab(p);
  let liveDispose = null;
  const dispose = () => { p.browserRequest++; p.browserFrameDispose?.(); liveDispose?.(); };
  if (ctx) ctx.onDispose(dispose); else p.workspaceDispose = dispose;
  const current = () => (ctx ? ctx.current() : agpadActive(p) && p.view === 'browser') && p.browserRequest === request && body.isConnected;
  const again = () => agbrowserMount(p, true, ctx);
  agbrowserStatus(p, body, 'Loading browser…', 'status', null, ctx);
  let surfaces = null, failed = false;
  try { surfaces = await agbrowserSurfaces(p, reconnect); } catch (_) { failed = true; }
  if (!current()) return;
  // A requested tab belongs to the built-in browser, so it is shown live whatever is configured.
  if ((tab || (!failed && !surfaces?.browsers.length)) && typeof agliveMount === 'function') {
    agliveMount(p.agentId, body, {current, onDispose: fn => { liveDispose = fn; }, tab,
      bar: ctx ? '' : agbrowserModeToggle(p, 'browser'), wire: host => agbrowserWireMode(p, host)});
    return;
  }
  if (failed) return agbrowserStatus(p, body, ctx ? 'Couldn’t load. Open Browser again to retry.' : "Couldn't load. Retry", 'alert', again, ctx);
  if (surfaces.agentId !== p.agentId) return;
  const {browsers} = surfaces;
  if (!browsers.length) return agbrowserStatus(p, body, 'Browser unavailable.', 'status', again, ctx);
  const saved = ls(agbrowserSelectionKey(surfaces.agentId));
  agbrowserShow(p, body, surfaces, browsers.find(item => item.id === saved) || browsers[0], ctx);
}

const AGBROWSER_TAB_ID = /^[0-9A-F]{32}$/, AGBROWSER_TAB_WAIT_MS = 10000, AGBROWSER_TAB_UNAVAILABLE = 'This agent’s browser can’t be opened here.';
// Chat's tab request waits here for the Browser mount it causes.
let agbrowserTabWanted = null;
function agbrowserTakeTab(p) {
  const wanted = agbrowserTabWanted;
  if (!wanted || wanted.agentId !== p.agentId) return null;
  agbrowserTabWanted = null;
  return Date.now() - wanted.at <= AGBROWSER_TAB_WAIT_MS ? wanted.tab : null;
}
async function agentBrowserOpenTab(agentId, tabId) {
  if (typeof embeddedAgentPane !== 'undefined' && embeddedAgentPane) return (await window.parent.agentBrowserOpenTab?.(agentId, tabId)) === true;
  if (typeof agentId !== 'string' || !agentId || typeof tabId !== 'string' || !AGBROWSER_TAB_ID.test(tabId)) return false;
  let wanted = null;
  const drop = () => { if (agbrowserTabWanted === wanted) agbrowserTabWanted = null; return false; };
  try {
    if (state.scope !== 'global' || state.globalTab !== 'agents') await selectGlobal('agents');
    const pane = _agpad, paneAgent = pane?.agentId;
    if (!paneAgent) throw new Error(AGBROWSER_TAB_UNAVAILABLE);
    if (!pane.views.includes('browser')) { pane.liveBrowser = true; agpadWorkspaceViewsSync(pane); pane.focusSurfaces?.paint?.(); }
    agbrowserTabWanted = wanted = {agentId: paneAgent, tab: tabId, at: Date.now()};
    await globalAgentsNavigate(paneAgent, {view: 'browser'});
    return _agpad?.agentId === paneAgent || drop();
  } catch (_) {
    drop();
    say(AGBROWSER_TAB_UNAVAILABLE, {error: true});
    return false;
  }
}
