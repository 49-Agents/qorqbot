function agfocusSurfacesMount(p, host) {
  if (!host || !p.agentId) return null;
  const strip = {agentId: p.agentId, dead: false, discovery: 'checking', surfaces: null, why: null, active: {kind: null, id: null}};
  const chipHtml = (attrs, name, label) => `<button type="button" class="attention-chip agfocus-surface-chip" ${attrs}>${(typeof T_VIEW_ICON === 'object' && T_VIEW_ICON[name]) || ''}<span class="attention-label">${label}</span></button>`;
  host.classList.add('agfocus-queues');
  host.setAttribute('aria-label', 'Notes, Browser, Desktop, Calendar and attention queue');
  host.innerHTML = `<div class="attention-stack agfocus-surfaces"><div class="agfocus-fixed" role="group" aria-label="Notes, Browser, Desktop and Calendar">${chipHtml('data-focus-notes aria-label="Notes" title="Notes"', 'notes', 'Notes')}${
    ['Browser', 'Desktop', 'Calendar'].map(label => chipHtml(`data-focus-surface="${label.toLowerCase()}" aria-disabled="true"`, label.toLowerCase(), label)).join('')}</div>
    <span class="agfocus-divider" aria-hidden="true"></span>
    <div class="agfocus-surface-board focus-signoff-queue" role="group" aria-label="Attention queue" hidden></div></div>
    <div class="agfocus-why" role="status" hidden></div>`;
  strip.signoffHost = $('.agfocus-surface-board', host);
  strip.chip = kind => host.querySelector(`[data-focus-surface="${kind}"]`);
  const chips = () => host.querySelectorAll('[data-focus-surface]');
  const why = $('.agfocus-why', host);
  // [enabled, label or reason, what the owner can do about it]
  const launcher = view => {
    if (view === 'calendar') return (p.views || []).includes('calendar') && (typeof agentPaneViewAllowed !== 'function' || agentPaneViewAllowed(p.workspaceRole, 'calendar'))
      ? [true, 'Calendar'] : [false, 'Only Ordubashy has the calendar.'];
    const browser = view === 'browser';
    if (p.workspaceScope !== 'global') return [false, `This agent has no ${view} here.`];
    if (!browser && p.workspaceRole !== 'ordubashy') return [false, 'Only Ordubashy has a desktop.'];
    if (strip.discovery === 'checking') return [false, `Checking whether this agent has a ${view}…`];
    if (strip.discovery === 'failed') return [false, `Could not check whether this agent has a ${view}.`, 'retry'];
    if (browser ? strip.surfaces.browsers.length > 0 || p.liveBrowser : strip.surfaces.desktop) return [true, browser ? 'Browser' : 'Desktop'];
    return browser ? [false, 'This agent has no browser yet.'] : [false, 'No desktop is set up. Add its address as DESKTOP_CONTROL_URL in Settings, under Environment.', 'settings'];
  };
  const openSettings = async () => {
    if (typeof embeddedAgentPane !== 'undefined' && embeddedAgentPane) { await parent.selectGlobal('settings'); return; }
    await selectGlobal('settings');
    settingsShowSection('environment');
  };
  const paintWhy = () => {
    const [on, text, fix] = strip.why ? launcher(strip.why) : [true];
    if (on || strip.chip(strip.why).hidden) strip.why = null;
    why.hidden = !strip.why;
    const shown = strip.why ? `${text}|${fix || ''}` : '';
    if (why.dataset.shown === shown) return;
    why.dataset.shown = shown;
    why.replaceChildren(...(strip.why ? [elt('span', '', text)] : []));
    if (!strip.why || !fix) return;
    const button = elt('button', 'btn-line btn-sm', fix === 'retry' ? 'Retry' : 'Open Settings');
    button.type = 'button';
    button.onclick = () => { if (fix === 'retry') strip.refresh(); else void openSettings(); };
    why.append(button);
  };
  const paintLaunchers = () => {
    const visible = {browser: true, desktop: typeof testingModeEnabled === 'function' && testingModeEnabled(),
      calendar: typeof calendarConnection === 'object' && calendarConnection.connected()};
    for (const chip of chips()) {
      const kind = chip.dataset.focusSurface, [on, text] = launcher(kind);
      chip.title = text;
      chip.setAttribute('aria-label', text);
      if (on && visible[kind]) chip.removeAttribute('aria-disabled'); else chip.setAttribute('aria-disabled', 'true');
      chip.hidden = !visible[kind];
    }
    const names = ['Notes', 'Browser', visible.desktop && 'Desktop', visible.calendar && 'Calendar'].filter(Boolean);
    host.setAttribute('aria-label', `${names.join(', ')} and attention queue`);
    $('.agfocus-fixed', host)?.setAttribute('aria-label', `${names.slice(0, -1).join(', ')} and ${names.at(-1)}`);
    paintWhy();
    agfocusDesktopTab(p);
  };
  const current = () => !strip.dead && p.focusSurfaces === strip;
  const ready = found => { if (found) strip.surfaces = found; strip.discovery = 'ready'; paintLaunchers(); };
  const discover = force => {
    if (p.workspaceScope !== 'global') return ready();
    if (!force && p.surfaces?.agentId === strip.agentId) return ready(p.surfaces);
    strip.discovery = 'checking';
    paintLaunchers();
    agbrowserSurfaces(p, force).then(found => {
      if (!current() || found.agentId !== strip.agentId) return;
      strip.surfaces = found;
      strip.discovery = 'ready';
    }, () => { if (current()) strip.discovery = 'failed'; }).then(() => { if (current()) paintLaunchers(); });
  };
  const openNotes = async () => {
    if (p.surface && await agpadSurfaceClose(p) === false) return;
    if (p.focusWorkspace?.isOpen?.()) await p.focusWorkspace.close();
    if (strip.dead || p.surface || p.focusWorkspace?.isOpen?.()) return;
    if (typeof focusJournal !== 'undefined') focusJournal.focus(p);
  };
  host.onclick = event => {
    const button = event.target.closest('button');
    if (!button || !host.contains(button)) return;
    if (button.hasAttribute('data-focus-notes')) { void openNotes(); return; }
    const kind = button.dataset.focusSurface;
    if (!kind) return;
    if (kind === 'calendar' && p.surface?.kind === 'calendar') { void agpadSurfaceClose(p); return; }
    const grey = button.getAttribute('aria-disabled') === 'true';
    strip.why = grey && strip.why !== kind ? kind : null;
    paintWhy();
    if (!grey) agpadRequestView(p, kind);
  };
  const press = () => { for (const chip of chips()) chip.setAttribute('aria-pressed', String(strip.active.kind === chip.dataset.focusSurface)); };
  strip.setActive = kind => { strip.active = {kind}; press(); };
  strip.refresh = () => { if (strip.discovery === 'failed') discover(true); };
  strip.paint = paintLaunchers;
  const stopTesting = typeof testingModeSubscribe === 'function' ? testingModeSubscribe(() => { if (!strip.dead) paintLaunchers(); }) : () => {};
  if (typeof testingModeReady === 'function') void testingModeReady();
  strip.dispose = () => {
    strip.dead = true;
    stopTesting();
    host.onclick = null;
    host.innerHTML = '';
    host.classList.remove('agfocus-queues');
  };
  press();
  discover(false);
  return strip;
}
