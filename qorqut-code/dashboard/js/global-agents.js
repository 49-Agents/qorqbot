// The Global Agents page: Ordubashy with its Chat and agent pane, or the one other agent a link opened.
let globalAgentsGeneration = 0;
let globalTestingModeUnsubscribe = null;
let globalRosterUnsubscribe = null;
let globalModeUnsubscribe = null;
// What the next render of the page opens, handed over by agentsOpen or by the page rendering itself again.
let globalAgentsPending = null;
const OVERSEER_ROLE = 'learning-applier';
const overseerRole = agent => (agent?.role?.id || agent?.role_id) === OVERSEER_ROLE;
const isOrdubashy = agent => (agent?.role?.id || agent?.role_id) === 'ordubashy';

// Attention links use the mounted page's normal selection path. The page shell
// and divider stay in place while the destination agent changes.
async function globalAgentsNavigate(agentId, options = {}) {
  const root = document.querySelector('.global-agents');
  if (!root?.openAgent) return false;
  return await root.openAgent(agentId, options) === true;
}
const GLOBAL_WORKSPACE_TERMINAL = '__qorqut_workspace_terminal__';
// One owner shell keeps the original id, route and tmux session. Older saved or
// linked Terminal 2/3 selections open it instead; their sessions and routes are untouched.
// `globalWorkspaceTerminalId` only recognizes a saved or linked id, whether or not the page still offers that entry.
const globalWorkspaceTerminalId = id => /^__qorqut_workspace_terminal(?:_[23])?__$/.test(id || '');
const globalWorkspaceTerminal = id => globalWorkspaceTerminalId(id)
  ? {id: GLOBAL_WORKSPACE_TERMINAL, label: 'Terminal', base: '/root/workspace-terminal'} : null;
// The shell is offered only while agents run in terminals. Where it is not offered, a saved or linked shell id is not an agent:
// it is read as "nothing saved" and the page opens Ordubashy without a message.
const globalRetiredSelection = globalWorkspaceTerminalId;
// Ordubashy, Learning Applier and the Watcher are singletons.
const GLOBAL_AGENT_ROLES = ['ordubashy', 'learning-applier', 'watcher'];
// Retired profiles and archival records never reach the list.
const globalActiveProfile = agent => !!agent && typeof agent.agent_id === 'string' && !agent.archival_record && (agent.status === undefined || agent.status === 'active');
// A global profile has ecosystem scope. These are the agents Settings lists and a profile link may name.
const globalRosterAgent = agent => globalActiveProfile(agent) && GLOBAL_AGENT_ROLES.includes(agent.role?.id || agent.role_id)
  && agent.scope?.kind === 'ecosystem';
// The Watcher is not an agent the page selects: its session is read in Ordubashy's Chat.
const globalWatcherAgent = agent => globalRosterAgent(agent) && (agent.role?.id || agent.role_id) === 'watcher';
const globalWatcher = () => globalAgentProfiles.find(globalWatcherAgent) || null;
const globalPageAgent = agent => globalRosterAgent(agent) && !globalWatcherAgent(agent);
// Retired or unknown agents are history, not something to open or start.
const GLOBAL_AGENT_UNAVAILABLE = 'This agent is no longer active. Its history is kept.';
const GLOBAL_TERMINAL_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="m7 9 3 3-3 3M13 15h4"/></svg>';
// An agent profile link opens an active global agent; any other agent is history only.
async function agentProfileOpen(agentId) {
  if (embeddedAgentPane) return window.parent.agentWorkspaceEscape?.({agent: agentId});
  const agents = await loadGlobalAgentProfiles().catch(() => []);
  if (!agents.some(agent => agent.agent_id === agentId && globalRosterAgent(agent))) { say(GLOBAL_AGENT_UNAVAILABLE); return; }
  await agentsOpen(agentId);
}
// Shows an agent on this page from anywhere in the app; without an id the page as it is (Ordubashy when it was not on screen).
// True when shown. A refused leave (unsaved work) is false and is not tried another way.
async function agentsOpen(agentId, {chat = false, view = null} = {}) {
  if (embeddedAgentPane) return await window.parent.agentsOpen(agentId, {chat, view}) === true;
  if (!document.querySelector('.global-agents')?.openAgent) {
    const opening = globalAgentsPending = {agentId, view};
    // The new history entry describes no workspace: without this, its popstate (js/agent-workspace.js) renders the page twice.
    agentWorkspaceApplied = JSON.stringify(null);
    await selectGlobal('agents');
    if (globalAgentsPending === opening) globalAgentsPending = null;
  }
  if (!agentId) return !!document.querySelector('.global-agents')?.openAgent;
  return globalAgentsNavigate(agentId, {chat, view}).catch(error => { say(error.message, {error: true}); return false; });
}
// The page's own controls, outside everything it redraws: Back to Ordubashy while another agent is on screen, the owner's
// workspace shell while agents run in terminals, and Settings.
const globalAgentsControls = () => `<button type="button" class="agents-back" hidden><span aria-hidden="true">←</span> Back to Ordubashy</button>
    <button type="button" class="agents-terminal" data-tip="Terminal" aria-label="Terminal" aria-pressed="false" hidden>${GLOBAL_TERMINAL_ICON}</button>
    <button type="button" class="agents-settings" data-global-settings data-tip="Settings" aria-label="Settings">${GLOBAL_ICONS.settings}</button>`;
async function renderGlobalAgents(c) {
  globalTestingModeUnsubscribe?.();
  globalTestingModeUnsubscribe = null;
  globalRosterUnsubscribe?.();
  globalRosterUnsubscribe = null;
  globalModeUnsubscribe?.();
  globalModeUnsubscribe = null;
  const generation = ++globalAgentsGeneration;
  const current = () => generation === globalAgentsGeneration && c.isConnected
    && state.scope === 'global' && state.globalTab === 'agents';
  c.innerHTML = '<section class="pane global-content"><div class="global-eyebrow">Global</div><h1>Agents</h1><p class="muted" role="status">Loading agents…</p></section>';
  let agents;
  try {
    // Read the owner preference together with the roster, before any Overseer
    // control is painted or its chat/workspace is mounted.
    const [profiles] = await Promise.all([
      globalAgentProfiles.length ? globalAgentProfiles : loadGlobalAgentProfiles(),
      testingModeReady(),
    ]);
    if (!Array.isArray(profiles)) throw new Error('The Global agent list is unavailable.');
    agents = profiles.filter(globalPageAgent);
  } catch (error) {
    if (!current()) return;
    c.innerHTML = `<section class="pane global-content"><div class="global-eyebrow">Global</div><h1>Agents</h1><p role="alert">${esc(uiFailure(error, {load: true}))}</p><button type="button" class="btn-line btn-sm" id="global-agents-retry">Try again</button></section>`;
    const asked = globalAgentsPending;
    $('#global-agents-retry', c).onclick = () => { globalAgentsPending = asked; renderGlobalAgents(c); };
    return;
  }
  if (!current()) return;
  const opening = globalAgentsPending;
  globalAgentsPending = null;
  // Asked each time, never kept: the answer can arrive after the first paint and changes after a switch.
  const shellMode = () => typeof agentMode !== 'undefined' && agentMode.terminals();
  c.innerHTML = `<div class="split global-agents agsplit">
    ${globalAgentsControls()}
    <section class="overseer-coming-soon" id="overseer-coming-soon" aria-label="Overseer" aria-live="polite" hidden>
      <div class="overseer-coming-soon-box">
        <h2>Overseer</h2>
        <p class="overseer-coming-soon-description">Overseer will be managing the agentic layer, tailoring Qorqbot for you on the lowest level.</p>
        <p class="overseer-coming-soon-hint">Available in testing mode only</p>
        <p class="overseer-coming-soon-error" role="alert" hidden></p>
        <button class="btn-line btn-sm overseer-coming-soon-retry" type="button" hidden>Try again</button>
      </div>
    </section>
    <section class="global-agent-session" aria-label="Agent session"><div class="chat agentchat" id="global-agent-chat"></div></section>
    <div class="agent-pane-divider" data-agent-pane-divider role="separator" aria-label="Chat and agent pane divider" aria-orientation="vertical" tabindex="0"></div>
    <aside class="tasks agpad" id="agpad" aria-label="Agent pane"></aside>
  </div>`;
  const root = $('.global-agents', c), pane = $('#global-agent-chat', c);
  const back = $('.agents-back', root), terminal = $('.agents-terminal', root);
  // The owner's workspace shell is offered while agents run in terminals. A link that names it while it is not offered
  // (or any other id that no longer exists) is not an error: it falls back to Ordubashy without a message.
  const paintShellEntry = () => { terminal.hidden = !shellMode(); };
  paintShellEntry();
  if (typeof uiSpeed !== 'undefined') uiSpeed.ready('agents');
  const hasWorkspaceShell = () => !terminal.hidden;
  const workspaceShell = id => hasWorkspaceShell() && typeof mountTerminal === 'function' ? globalWorkspaceTerminal(id) : null;
  const comingSoon = $('#overseer-coming-soon', c);
  const comingSoonError = $('.overseer-coming-soon-error', comingSoon);
  const comingSoonRetry = $('.overseer-coming-soon-retry', comingSoon);
  const params = new URLSearchParams(location.search);
  const linkedFocus = params.has('focus_item');
  const linkedWorkspace = agTakeLinkedWorkspace('#/global/agents');
  let selected, selectionVersion = 0;
  const paintSelection = () => {
    const lead = agents.find(isOrdubashy);
    back.hidden = !lead || selected === lead.agent_id;
    terminal.setAttribute('aria-pressed', String(selected === GLOBAL_WORKSPACE_TERMINAL));
    if (typeof replyNotifications !== 'undefined') replyNotifications.paint();
  };

  // ---- selection
  // Selecting an agent mounts its Chat and its agent pane; the backend session is never started or stopped by selecting.
  let shellMounted = false;
  const disposeChat = () => {
    agentViewDispose();
    // Leaving the shell closes its viewer; the shell itself keeps running on the server.
    if (shellMounted) { shellMounted = false; if (typeof teardownTerm === 'function') teardownTerm(); }
  };
  let gated = false;
  const paintComingSoonError = () => {
    const failed = testingModeFailed();
    comingSoonError.hidden = !failed;
    comingSoonError.textContent = failed ? testingModeMessage() : '';
    comingSoonRetry.hidden = !failed;
    comingSoonRetry.disabled = false;
  };
  const leaveComingSoon = () => {
    if (comingSoon.hidden) return;
    comingSoon.hidden = true;
    root.classList.remove('overseer-gated');
  };
  const enterComingSoon = () => {
    gated = true;
    // Release only this browser view. The backend agent session,
    // permissions and saved data stay exactly as they were.
    disposeChat();
    if (typeof agpadDispose === 'function') agpadDispose();
    pane.innerHTML = '';
    pane.dataset.agentPane = 'off';
    root.classList.add('overseer-gated');
    comingSoon.hidden = false;
    paintComingSoonError();
  };
  // The roster changes while the page is open (an agent is added or retired): the page follows without touching the chat,
  // the agent pane or the selection.
  const rosterKey = list => list.map(agent => [agent.agent_id, agent.role?.id].join('|')).join('\n');
  let rosterReading = false, rosterAgain = false;
  const refreshRoster = async () => {
    if (rosterReading) { rosterAgain = true; return; }
    rosterReading = true;
    try {
      if (typeof uiReads !== 'undefined') uiReads.invalidate('agent-roster');   // never the snapshot from before the change
      const profiles = await loadGlobalAgentProfiles();
      if (!current() || !Array.isArray(profiles)) return;
      const next = profiles.filter(globalPageAgent);
      const changed = rosterKey(next) !== rosterKey(agents);
      agents = next;
      if (changed) paintSelection();
    } catch (_) { /* the next change event reads it again */ }
    finally { rosterReading = false; if (rosterAgain) { rosterAgain = false; if (current()) void refreshRoster(); } }
  };
  if (typeof onChange === 'function') globalRosterUnsubscribe = onChange(['agents'], null, () => { void refreshRoster(); });
  const select = (agent, requestedView = null, leaveChecked = false) => {
    if (!current()) return;
    const selection = leaveChecked || ++selectionVersion;
    const workspace = typeof agent === 'string' ? workspaceShell(agent) : null;
    const id = workspace ? workspace.id : agent?.agent_id;
    if (!id) return;
    const comingSoonTarget = !workspace && overseerRole(agent) && !testingModeEnabled();
    if (selected === id) {
      if (comingSoonTarget) {
        if (!gated) enterComingSoon();
        return;
      }
      if (gated) { gated = false; selected = null; }
      else {
        if (requestedView && _agpad?.agentId === id) return agpadRequestView(_agpad, requestedView);
        return true;
      }
    }
    if (!leaveChecked && typeof agentWorkspaceCanLeave === 'function' && (_agpad?.workspaceFrame || _agpad?.journalMount || _agpad?.agenticLayerMount || _agpad?.surface?.beforeLeave || _agpad?.focusWorkspace?.isOpen?.() || _agpad?.explorerWorkspace?.isOpen?.() || _agpad?.workWorkspace?.isOpen?.()
        || (['focus', 'explorer', 'work'].includes(_agpad?.view) && typeof agentWorkspacePairedBusy === 'function' && agentWorkspacePairedBusy()))) {
      const previous = _agpad, frame = previous.workspaceFrame, journal = previous.journalMount, editor = previous.agenticLayerMount;
      return agentWorkspaceCanLeave(previous).then(ok => {
        if (ok && selection === selectionVersion && _agpad === previous && previous.workspaceFrame === frame && previous.journalMount === journal
            && previous.agenticLayerMount === editor)
          return select(agent, requestedView, selection);
        return false;
      });
    }
    selected = id;
    root.dataset.workspaceAgent = id;
    root.phoneSelect?.(workspace ? 'Terminal' : agent.display_name || agent.name, requestedView);
    paintSelection();
    if (comingSoonTarget) { enterComingSoon(); return; }
    gated = false;
    leaveComingSoon();
    pane.dataset.agentPane = workspace ? 'off' : 'on';
    disposeChat();
    if (!workspace) mountAgentView(pane, agent, {isCurrent: () => current() && selected === agent.agent_id});
    else { mountTerminal(selected, pane, () => {}, workspace.base); shellMounted = true; }
    agpadMount(workspace ? '' : (agent.display_name || agent.name), $('#agpad', c), workspace ? {
      project: null, open: false, isCurrent: () => false,
    } : {
      project: null, agentId: agent.agent_id, workspaceScope: 'global', workspaceRole: agent.role?.id || null,
      initialView: requestedView, open: true,
      isCurrent: () => current() && selected === agent.agent_id,
    });
  };
  comingSoonRetry.onclick = async () => {
    comingSoonRetry.disabled = true;
    comingSoonError.hidden = false;
    comingSoonError.textContent = 'Retrying Testing mode…';
    await testingModeLoad(true);
    if (!current()) return;
    if (testingModeFailed()) { paintComingSoonError(); return; }
    renderAgain();
  };
  // Rendering the page again keeps the agent on screen.
  const renderAgain = () => { globalAgentsPending = {agentId: selected}; renderTab(); };
  // Another tab or device can change the owner preference. Close an active
  // Overseer view at once; the backend session is never stopped.
  globalTestingModeUnsubscribe = testingModeSubscribe(() => {
    if (!current()) return;
    const chosen = agents.find(agent => agent.agent_id === selected);
    if (chosen && overseerRole(chosen)) renderAgain();
  });
  $('.agents-settings', root).onclick = () => goGlobalTab('settings');
  terminal.onclick = () => select(GLOBAL_WORKSPACE_TERMINAL);
  back.onclick = () => select(agents.find(isOrdubashy));
  $('.global-agents', c).openAgent = async (id, {chat = false, view = null} = {}) => {
    ++selectionVersion;
    if (!current()) return;
    const agent = agents.find(candidate => candidate.agent_id === id);
    if (!agent) {
      const watcher = globalWatcher();
      if (watcher && watcher.agent_id === id) return root.openWatcher();
      throw new Error(GLOBAL_AGENT_UNAVAILABLE);
    }
    const gateTarget = overseerRole(agent) && !testingModeEnabled();
    const selectedRequest = select(agent, gateTarget ? null : view), selection = selectionVersion;
    const selectedResult = await selectedRequest;
    // A cancelled unsaved-edit prompt, the Testing mode gate or a newer selection
    // must stay where it is; no chat or workspace control is focused.
    if (selection !== selectionVersion || selectedResult === false || !current() || selected !== id || gated || _agpad?.agentId !== id) return false;
    if (!gateTarget && view && agpadShownView(_agpad) !== view) return false;
    root.phoneReveal?.(!chat && !!view);
    if (chat) {
      if (await globalAgentViewActive?.showMainChat() === false) return false;
      pane.querySelector('.gchat-jump')?.click();
      pane.querySelector('.gchat-composer textarea')?.focus({preventScroll: true});
    }
    return true;
  };
  // The Watcher's session is read in Ordubashy's Chat.
  root.openWatcher = async () => {
    const lead = agents.find(isOrdubashy), watcher = globalWatcher();
    if (!lead || !watcher) { say(GLOBAL_AGENT_UNAVAILABLE); return false; }
    if (!await root.openAgent(lead.agent_id)) return false;
    return await globalAgentViewActive.openSession({id: watcher.agent_id, title: 'Watcher', watcher: true}) !== false;
  };
  const linkedAgent = params.get('agent');
  if (linkedAgent) { const url = new URL(location.href); url.searchParams.delete('agent'); history.replaceState(null, '', url); }
  let request = agentWorkspaceTakeRequest();
  // ?workspace=calendar opens the coordinator's Calendar view; without that agent it is explicitly unavailable.
  if (!request && linkedWorkspace === 'calendar') {
    const coordinator = agents.find(isOrdubashy);
    if (!coordinator) { agentWorkspaceUnavailable(c, 'calendar'); return; }
    request = {agentId: coordinator.agent_id, view: 'calendar'};
  }
  const fresh = !!request;
  if (!request && !opening && !linkedAgent && !linkedFocus) request = agentWorkspaceRehydrate();
  // A plain visit opens Ordubashy. Another agent is opened only by what asks for it now (agentsOpen, a link, a redirect)
  // or by the workspace this history entry describes.
  const asked = opening?.agentId || request?.agentId || linkedAgent;
  const savedShell = globalRetiredSelection(asked), staleShell = savedShell && !workspaceShell(asked);
  // The shell has no workspace view, so a stored workspace descriptor for it means nothing.
  if (savedShell) request = null;
  // Journal is a Testing mode view: a legacy link or stored descriptor for it opens the agent's default view while Testing mode is off.
  if (request?.view === 'journal' && !testingModeEnabled()) { request = null; agentWorkspaceStore(null); }
  const watcher = globalWatcher(), toWatcher = !!watcher && [opening?.agentId, linkedAgent].includes(watcher.agent_id);
  let target = savedShell ? (staleShell ? undefined : GLOBAL_WORKSPACE_TERMINAL) : agents.find(a => a.agent_id === asked);
  // A stored Project descriptor for an agent whose pane no longer offers it is dropped, leaving the agent on its own default view.
  if (request?.view === 'project' && target && !agentWorkspaceDescriptorRole('project', target.role?.id)) {
    agentWorkspaceStore(null);
    request = null;
  }
  // A stored destination can outlive its agent or that agent's view: it is dropped for Ordubashy.
  if (request && !fresh && (!target || !agentWorkspaceDescriptorRole(request.view, target.role?.id))) {
    agentWorkspaceStore(null);
    request = null;
    target = undefined;
  }
  // A link just followed says so instead: it never falls back to another agent's content.
  if (request && !target) {
    const lead = agents.find(isOrdubashy);
    c.innerHTML = `<div class="split global-agents agsplit pad-off">${globalAgentsControls()}<section class="pane global-content"><div class="global-eyebrow">Global</div><h1>Agents</h1><p role="alert">${esc(GLOBAL_AGENT_UNAVAILABLE)}</p></section></div>`;
    $('.agents-settings', c).onclick = () => goGlobalTab('settings');
    $('.agents-back', c).hidden = !lead;
    $('.agents-back', c).onclick = () => agentsOpen(lead.agent_id);
    return;
  }
  // A saved or linked agent that is no longer an active global opens nothing of its own.
  if (asked && !target && !staleShell && !toWatcher) say(GLOBAL_AGENT_UNAVAILABLE);
  // ?workspace= links translate at this boundary: Tables has no view of its own; Calendar became a request above.
  const linkedView = ['calendar', 'tables'].includes(linkedWorkspace) ? null : linkedWorkspace;
  agentWorkspaceRequest = request;
  agentWorkspaceApplied = JSON.stringify(request || null);
  const first = target || agents.find(isOrdubashy) || (workspaceShell(GLOBAL_WORKSPACE_TERMINAL) ? GLOBAL_WORKSPACE_TERMINAL : null);
  if (first) {
    if (typeof mountPhoneWorkspace === 'function') mountPhoneWorkspace(root);
    select(first, request?.view || opening?.view || linkedView);
    if (linkedFocus) root.phoneReveal?.(true);
    else if (!fresh && !linkedView) root.phoneReveal?.(!!first.agent_id && history.state?.phoneWork === first.agent_id);
    // agentsOpen opens the Watcher itself, after this render.
    if (toWatcher && !opening) void root.openWatcher();
  }
  else pane.innerHTML = '<p class="muted" role="status">No agents are available.</p>';
  const firstVersion = selectionVersion;
  agentWorkspaceRequest = null;
  // The mode can be answered a moment after this first paint, and changes after a switch followed by a reload. The page follows it:
  // the Terminal button appears or goes, a shell that is open when terminals end gives way to Ordubashy, and a shell id that was
  // linked (and so fell back above) opens when terminals turn out to be on, if nothing else was chosen meanwhile.
  // The Chat of the agent that stays open gets or loses its Terminal view: that is decided when the view is mounted
  // (js/agent-terminal-view.js), so a mode answered after the first paint mounts it again.
  const remountAgentChat = () => {
    const agent = agents.find(a => a.agent_id === selected);
    if (!agent || gated || pane.dataset.agentPane !== 'on') return;
    disposeChat();
    mountAgentView(pane, agent, {isCurrent: () => current() && selected === agent.agent_id});
  };
  const onModeChanged = () => {
    if (!current()) return;
    const had = hasWorkspaceShell(), before = selectionVersion;
    paintShellEntry();
    if (had !== hasWorkspaceShell()) {
      if (had && selected === GLOBAL_WORKSPACE_TERMINAL) {
        const lead = agents.find(isOrdubashy);
        selected = null;
        if (lead) select(lead); else { disposeChat(); pane.innerHTML = '<p class="muted" role="status">No agents are available.</p>'; }
      } else if (savedShell && selectionVersion === firstVersion) select(GLOBAL_WORKSPACE_TERMINAL);
      paintSelection();
    }
    if (selectionVersion === before) remountAgentChat();
  };
  document.addEventListener('agent-mode-changed', onModeChanged);
  globalModeUnsubscribe = () => document.removeEventListener('agent-mode-changed', onModeChanged);
}
