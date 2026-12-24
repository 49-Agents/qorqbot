// ------------------------------------------------------------ Focus surfaces strip
// One row: Notes, Browser, Desktop (Testing mode only) and Calendar stay fixed, then a quiet divider and the scrolling attention queue.
// Notes (the Journal's feather) returns to the owner's notes: it closes whatever is open on the board and puts the caret there.
const AGFOCUS_SURFACES = [['browser', 'Browser'], ['desktop', 'Desktop'], ['calendar', 'Calendar']];
const agfocusSurfaceIcon = name => (typeof T_VIEW_ICON === 'object' && T_VIEW_ICON[name]) || '';

function agfocusSurfacesMount(p, host) {
  if (!host || !p.agentId) return null;
  const strip = { agentId: p.agentId, dead: false, discovery: 'checking', surfaces: null, active: { kind: null, id: null } };
  host.classList.add('agfocus-queues');
  host.setAttribute('aria-label', 'Notes, Browser, Desktop, Calendar and attention queue');
  host.innerHTML = `<div class="attention-stack agfocus-surfaces"><div class="agfocus-fixed" role="group" aria-label="Notes, Browser, Desktop and Calendar"><button type="button" class="attention-chip agfocus-surface-chip" data-focus-notes aria-label="Notes" title="Notes">${agfocusSurfaceIcon('notes')}<span class="attention-label">Notes</span></button>${AGFOCUS_SURFACES.map(([view, label]) =>
    `<button type="button" class="attention-chip agfocus-surface-chip" data-focus-surface="${view}" aria-disabled="true">${agfocusSurfaceIcon(view)}<span class="attention-label">${label}</span></button>`).join('')}</div>
    <span class="agfocus-divider" aria-hidden="true"></span>
    <div class="agfocus-surface-board focus-signoff-queue" role="group" aria-label="Attention queue" hidden></div></div>`;
  strip.signoffHost = $('.agfocus-surface-board', host);
  // A launcher is enabled only by this agent's own resolved browser-surface binding (the existing cached discovery),
  // within the scope discovery covers; Desktop is also limited to Ordubashy. Pending, failed and empty read differently.
  // Browser is also enabled by the agent's built-in browser (p.liveBrowser), which needs no configured viewer.
  const launcher = view => {
    // Calendar needs no browser discovery: it is offered wherever the pane has the Calendar view (Ordubashy).
    if (view === 'calendar') return (p.views || []).includes('calendar') && (typeof agentPaneViewAllowed !== 'function' || agentPaneViewAllowed(p.workspaceRole, 'calendar'))
      ? [true, 'Calendar'] : [false, 'Calendar unavailable: only Ordubashy has the calendar'];
    const name = view === 'browser' ? 'Browser' : 'Desktop', found = strip.surfaces;
    if (p.workspaceScope !== 'global') return [false, `${name} unavailable: not offered for this agent here`];
    if (strip.discovery === 'checking') return [false, `${name}: checking this agent’s configuration`];
    if (strip.discovery === 'failed') return [false, `${name} could not be checked. Refresh Focus to retry`];
    if (view === 'desktop' && p.workspaceRole !== 'ordubashy') return [false, 'Desktop unavailable: only Ordubashy has a desktop'];
    const bound = view === 'browser' ? found.browsers.length > 0 || !!p.liveBrowser : !!found.desktop;
    return bound ? [true, name] : [false, `${name} unavailable: no configured ${view} for this agent`];
  };
  // Calendar shows only while a calendar is known to be connected (js/global-calendar.js); until then there is no launcher at all.
  const calendarShown = () => typeof calendarConnection === 'object' && calendarConnection.connected();
  // Desktop shows only in Testing mode (owner's choice); an unknown or failed Testing mode read keeps it hidden.
  const desktopShown = () => typeof testingModeEnabled === 'function' && testingModeEnabled();
  const paintLaunchers = () => {
    for (const chip of host.querySelectorAll('[data-focus-surface]')) {
      const kind = chip.dataset.focusSurface;
      const [on, text] = launcher(kind);
      const shown = kind === 'calendar' ? calendarShown() : kind === 'desktop' ? desktopShown() : true;
      chip.title = text; chip.setAttribute('aria-label', text);
      if (on && shown) chip.removeAttribute('aria-disabled'); else chip.setAttribute('aria-disabled', 'true');
      chip.hidden = !shown;
    }
    const fixed = ['Notes', 'Browser', desktopShown() && 'Desktop', calendarShown() && 'Calendar'].filter(Boolean).join(', ').replace(/, ([^,]+)$/, ' and $1');
    host.setAttribute('aria-label', `${fixed.replace(' and ', ', ')} and attention queue`);
    $('.agfocus-fixed', host)?.setAttribute('aria-label', fixed);
    agfocusDesktopTab(p);
  };
  // Reuses the pane's cached or pending discovery; only an explicit retry after failure forces another read.
  const discover = force => {
    if (p.workspaceScope !== 'global') { strip.discovery = 'ready'; paintLaunchers(); return; }
    const cached = !force && p.surfaces?.agentId === strip.agentId ? p.surfaces : null;
    if (cached) { strip.surfaces = cached; strip.discovery = 'ready'; paintLaunchers(); return; }
    strip.discovery = 'checking'; paintLaunchers();
    agbrowserSurfaces(p, force).then(found => {
      if (strip.dead || p.focusSurfaces !== strip || found.agentId !== strip.agentId) return;
      strip.surfaces = found; strip.discovery = 'ready';
    }, () => {
      if (strip.dead || p.focusSurfaces !== strip) return;
      strip.discovery = 'failed';
    }).then(() => { if (!strip.dead && p.focusSurfaces === strip) paintLaunchers(); });
  };
  // A refused close (unsaved work the owner chose to keep) leaves the open item where it is.
  const openNotes = async () => {
    if (p.surface && await agpadSurfaceClose(p) === false) return;
    if (p.focusWorkspace?.isOpen?.()) await p.focusWorkspace.close();
    if (strip.dead || p.surface || p.focusWorkspace?.isOpen?.()) return;
    (typeof focusJournal !== 'undefined' ? focusJournal : typeof focusText !== 'undefined' ? focusText : null)?.focus(p);
  };
  host.onclick = event => {
    const button = event.target.closest('button');
    if (!button || !host.contains(button)) return;
    if (button.hasAttribute('data-focus-notes')) { void openNotes(); return; }
    // Calendar has no Close bar: pressing its launcher again closes it.
    if (button.dataset.focusSurface === 'calendar' && p.surface?.kind === 'calendar') { void agpadSurfaceClose(p); return; }
    if (button.dataset.focusSurface) { if (button.getAttribute('aria-disabled') !== 'true') agpadRequestView(p, button.dataset.focusSurface); return; }
  };
  const applyActive = () => {
    for (const chip of host.querySelectorAll('[data-focus-surface]')) chip.setAttribute('aria-pressed', String(strip.active.kind === chip.dataset.focusSurface));
  };
  strip.setActive = (kind, id = null) => { strip.active = { kind, id }; applyActive(); };
  strip.chip = kind => host.querySelector(`[data-focus-surface="${kind}"]`);
  strip.refresh = () => { if (strip.discovery === 'failed') discover(true); };
  strip.paint = paintLaunchers;
  const stopTesting = typeof testingModeSubscribe === 'function' ? testingModeSubscribe(() => { if (!strip.dead) paintLaunchers(); }) : () => {};
  if (typeof testingModeReady === 'function') void testingModeReady();
  strip.dispose = () => { strip.dead = true; stopTesting(); host.onclick = null; host.innerHTML = ''; host.classList.remove('agfocus-queues'); };
  applyActive();
  discover(false);
  return strip;
}
