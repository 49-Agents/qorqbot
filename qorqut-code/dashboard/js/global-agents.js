let globalAgentsGeneration = 0;
let globalTestingModeUnsubscribe = null, globalRosterUnsubscribe = null, globalModeUnsubscribe = null;
let globalAgentsPending = null;
const overseerRole = agent => (agent?.role?.id || agent?.role_id) === 'learning-applier';
const isOrdubashy = agent => (agent?.role?.id || agent?.role_id) === 'ordubashy';

async function globalAgentsNavigate(agentId, options = {}) {
  const root = document.querySelector('.global-agents');
  return !!root?.openAgent && await root.openAgent(agentId, options) === true;
}
const GLOBAL_WORKSPACE_TERMINAL = '__qorqut_workspace_terminal__';
// The shell is offered only while agents run in terminals. Retired Terminal 2/3 ids open it too.
const globalRetiredSelection = id => /^__qorqut_workspace_terminal(?:_[23])?__$/.test(id || '');
const globalWorkspaceTerminal = id => globalRetiredSelection(id) ? {id: GLOBAL_WORKSPACE_TERMINAL, label: 'Terminal', base: '/root/workspace-terminal'} : null;
// Singletons: Ordubashy, the Learning Applier and the Watcher.
const globalRosterAgent = agent => !!agent && typeof agent.agent_id === 'string' && !agent.archival_record && (agent.status === undefined || agent.status === 'active')
  && ['ordubashy', 'learning-applier', 'watcher'].includes(agent.role?.id || agent.role_id) && agent.scope?.kind === 'ecosystem';
const globalWatcherAgent = agent => globalRosterAgent(agent) && (agent.role?.id || agent.role_id) === 'watcher';
const globalWatcher = () => globalAgentProfiles.find(globalWatcherAgent) || null;
const globalPageAgent = agent => globalRosterAgent(agent) && !globalWatcherAgent(agent);
const GLOBAL_AGENT_UNAVAILABLE = 'This agent is no longer active. Its history is kept.';

async function agentProfileOpen(agentId) {
  if (embeddedAgentPane) return window.parent.agentWorkspaceEscape?.({agent: agentId});
  const agents = await loadGlobalAgentProfiles().catch(() => []);
  if (!agents.some(agent => agent.agent_id === agentId && globalRosterAgent(agent))) { say(GLOBAL_AGENT_UNAVAILABLE); return; }
  await agentsOpen(agentId);
}
async function agentsOpen(agentId, {chat = false, view = null} = {}) {
  if (embeddedAgentPane) return await window.parent.agentsOpen(agentId, {chat, view}) === true;
  const mounted = () => !!document.querySelector('.global-agents')?.openAgent;
  if (!mounted()) {
    const opening = globalAgentsPending = {agentId, view};
    agentWorkspaceApplied = 'null'; // else the new history entry's popstate renders the page twice
    await selectGlobal('agents');
    if (globalAgentsPending === opening) globalAgentsPending = null;
  }
  if (!agentId) return mounted();
  return globalAgentsNavigate(agentId, {chat, view}).catch(error => { say(error.message, {error: true}); return false; });
}
const globalAgentsControls = () => `<button type="button" class="agents-back" hidden><span aria-hidden="true">←</span> Back to Ordubashy</button>
    <button type="button" class="agents-terminal" data-tip="Terminal" aria-label="Terminal" aria-pressed="false" hidden><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="m7 9 3 3-3 3M13 15h4"/></svg></button>
    <button type="button" class="agents-settings" data-global-settings data-tip="Settings" aria-label="Settings">${GLOBAL_ICONS.settings}</button>`;

async function renderGlobalAgents(c) {
  globalTestingModeUnsubscribe?.();
  globalRosterUnsubscribe?.();
  globalModeUnsubscribe?.();
  globalTestingModeUnsubscribe = globalRosterUnsubscribe = globalModeUnsubscribe = null;
  const generation = ++globalAgentsGeneration;
  const current = () => generation === globalAgentsGeneration && c.isConnected && state.scope === 'global' && state.globalTab === 'agents';
  const page = inside => `<section class="pane global-content"><div class="global-eyebrow">Global</div><h1>Agents</h1>${inside}</section>`;
  c.innerHTML = page('<p class="muted" role="status">Loading agents…</p>');
  let agents;
  try {
    const [profiles] = await Promise.all([globalAgentProfiles.length ? globalAgentProfiles : loadGlobalAgentProfiles(), testingModeReady()]);
    if (!Array.isArray(profiles)) throw new Error('The Global agent list is unavailable.');
    agents = profiles.filter(globalPageAgent);
  } catch (error) {
    if (!current()) return;
    c.innerHTML = page(`<p role="alert">${esc(uiFailure(error, {load: true}))}</p><button type="button" class="btn-line btn-sm" id="global-agents-retry">Try again</button>`);
    const asked = globalAgentsPending;
    $('#global-agents-retry', c).onclick = () => { globalAgentsPending = asked; renderGlobalAgents(c); };
    return;
  }
  if (!current()) return;
  const opening = globalAgentsPending;
  globalAgentsPending = null;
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
  const paintShellEntry = () => { terminal.hidden = !shellMode(); };
  paintShellEntry();
  if (typeof uiSpeed !== 'undefined') uiSpeed.ready('agents');
  const hasWorkspaceShell = () => !terminal.hidden;
  const workspaceShell = id => hasWorkspaceShell() && typeof mountTerminal === 'function' ? globalWorkspaceTerminal(id) : null;
  const comingSoon = $('#overseer-coming-soon', c);
  const comingSoonError = $('.overseer-coming-soon-error', comingSoon), comingSoonRetry = $('.overseer-coming-soon-retry', comingSoon);
  const params = new URLSearchParams(location.search);
  const linkedFocus = params.has('focus_item');
  const linkedWorkspace = agTakeLinkedWorkspace('#/global/agents');
  let selected, selectionVersion = 0;
  const coordinator = () => agents.find(isOrdubashy);
  const paintSelection = () => {
    const lead = coordinator();
    back.hidden = !lead || selected === lead.agent_id;
    terminal.setAttribute('aria-pressed', String(selected === GLOBAL_WORKSPACE_TERMINAL));
    if (typeof replyNotifications !== 'undefined') replyNotifications.paint();
  };

  let shellMounted = false;
  const disposeChat = () => {
    agentViewDispose();
    if (shellMounted) { shellMounted = false; if (typeof teardownTerm === 'function') teardownTerm(); }
  };
  let gated = false;
  const paintComingSoonError = () => {
    const failed = testingModeFailed();
    comingSoonError.hidden = comingSoonRetry.hidden = !failed;
    comingSoonError.textContent = failed ? testingModeMessage() : '';
    comingSoonRetry.disabled = false;
  };
  const leaveComingSoon = () => {
    if (comingSoon.hidden) return;
    comingSoon.hidden = true;
    root.classList.remove('overseer-gated');
  };
  const enterComingSoon = () => {
    gated = true;
    disposeChat();
    if (typeof agpadDispose === 'function') agpadDispose();
    pane.innerHTML = '';
    pane.dataset.agentPane = 'off';
    root.classList.add('overseer-gated');
    comingSoon.hidden = false;
    paintComingSoonError();
  };
  const rosterKey = list => list.map(agent => [agent.agent_id, agent.role?.id].join('|')).join('\n');
  let rosterReading = false, rosterAgain = false;
  const refreshRoster = async () => {
    if (rosterReading) { rosterAgain = true; return; }
    rosterReading = true;
    try {
      if (typeof uiReads !== 'undefined') uiReads.invalidate('agent-roster');
      const profiles = await loadGlobalAgentProfiles();
      if (!current() || !Array.isArray(profiles)) return;
      const next = profiles.filter(globalPageAgent), changed = rosterKey(next) !== rosterKey(agents);
      agents = next;
      if (changed) paintSelection();
    } catch (_) {}
    finally { rosterReading = false; if (rosterAgain) { rosterAgain = false; if (current()) void refreshRoster(); } }
  };
  if (typeof onChange === 'function') globalRosterUnsubscribe = onChange(['agents'], null, () => { void refreshRoster(); });
  const select = (agent, requestedView = null, leaveChecked = false) => {
    if (!current()) return;
    const selection = leaveChecked || ++selectionVersion;
    const shell = typeof agent === 'string' ? workspaceShell(agent) : null;
    const id = shell ? shell.id : agent?.agent_id;
    if (!id) return;
    const comingSoonTarget = !shell && overseerRole(agent) && !testingModeEnabled();
    if (selected === id) {
      if (comingSoonTarget) {
        if (!gated) enterComingSoon();
        return;
      }
      if (!gated) return requestedView && _agpad?.agentId === id ? agpadRequestView(_agpad, requestedView) : true;
      gated = false;
      selected = null;
    }
    if (!leaveChecked && typeof agentWorkspaceCanLeave === 'function' && (_agpad?.workspaceFrame || _agpad?.journalMount || _agpad?.agenticLayerMount || _agpad?.surface?.beforeLeave
        || _agpad?.focusWorkspace?.isOpen?.() || _agpad?.explorerWorkspace?.isOpen?.() || _agpad?.workWorkspace?.isOpen?.()
        || (['focus', 'explorer', 'work'].includes(_agpad?.view) && typeof agentWorkspacePairedBusy === 'function' && agentWorkspacePairedBusy()))) {
      const previous = _agpad, {workspaceFrame, journalMount, agenticLayerMount} = previous;
      return agentWorkspaceCanLeave(previous).then(ok => ok && selection === selectionVersion && _agpad === previous && previous.workspaceFrame === workspaceFrame
        && previous.journalMount === journalMount && previous.agenticLayerMount === agenticLayerMount ? select(agent, requestedView, selection) : false);
    }
    selected = id;
    root.dataset.workspaceAgent = id;
    root.phoneSelect?.(shell ? 'Terminal' : agent.display_name || agent.name, requestedView);
    paintSelection();
    if (comingSoonTarget) { enterComingSoon(); return; }
    gated = false;
    leaveComingSoon();
    pane.dataset.agentPane = shell ? 'off' : 'on';
    disposeChat();
    const isCurrent = () => current() && selected === agent.agent_id;
    if (!shell) mountAgentView(pane, agent, {isCurrent});
    else { mountTerminal(selected, pane, () => {}, shell.base); shellMounted = true; }
    agpadMount(shell ? '' : (agent.display_name || agent.name), $('#agpad', c), shell ? {project: null, open: false, isCurrent: () => false}
      : {project: null, agentId: agent.agent_id, workspaceScope: 'global', workspaceRole: agent.role?.id || null, initialView: requestedView, open: true, isCurrent});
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
  const renderAgain = () => { globalAgentsPending = {agentId: selected}; renderTab(); };
  globalTestingModeUnsubscribe = testingModeSubscribe(() => {
    if (!current()) return;
    const chosen = agents.find(agent => agent.agent_id === selected);
    if (chosen && overseerRole(chosen)) renderAgain();
  });
  $('.agents-settings', root).onclick = () => goGlobalTab('settings');
  terminal.onclick = () => select(GLOBAL_WORKSPACE_TERMINAL);
  back.onclick = () => select(coordinator());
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
    const pending = select(agent, gateTarget ? null : view), selection = selectionVersion;
    const result = await pending;
    if (selection !== selectionVersion || result === false || !current() || selected !== id || gated || _agpad?.agentId !== id) return false;
    if (!gateTarget && view && agpadShownView(_agpad) !== view) return false;
    root.phoneReveal?.(!chat && !!view);
    if (chat) {
      if (await globalAgentViewActive?.showMainChat() === false) return false;
      pane.querySelector('.gchat-jump')?.click();
      pane.querySelector('.gchat-composer textarea')?.focus({preventScroll: true});
    }
    return true;
  };
  root.openWatcher = async () => {
    const lead = agents.find(isOrdubashy), watcher = globalWatcher();
    if (!lead || !watcher) { say(GLOBAL_AGENT_UNAVAILABLE); return false; }
    if (!await root.openAgent(lead.agent_id)) return false;
    return await globalAgentViewActive.openSession({id: watcher.agent_id, title: 'Watcher', watcher: true}) !== false;
  };
  const linkedAgent = params.get('agent');
  if (linkedAgent) { const url = new URL(location.href); url.searchParams.delete('agent'); history.replaceState(null, '', url); }
  let request = agentWorkspaceTakeRequest();
  if (!request && linkedWorkspace === 'calendar') {
    const lead = coordinator();
    if (!lead) { agentWorkspaceUnavailable(c, 'calendar'); return; }
    request = {agentId: lead.agent_id, view: 'calendar'};
  }
  const fresh = !!request;
  if (!request && !opening && !linkedAgent && !linkedFocus) request = agentWorkspaceRehydrate();
  const asked = opening?.agentId || request?.agentId || linkedAgent;
  const savedShell = globalRetiredSelection(asked), staleShell = savedShell && !workspaceShell(asked);
  if (savedShell) request = null;
  if (request?.view === 'journal' && !testingModeEnabled()) { request = null; agentWorkspaceStore(null); }
  const watcher = globalWatcher(), toWatcher = !!watcher && [opening?.agentId, linkedAgent].includes(watcher.agent_id);
  let target = savedShell ? (staleShell ? undefined : GLOBAL_WORKSPACE_TERMINAL) : agents.find(a => a.agent_id === asked);
  const drop = () => { agentWorkspaceStore(null); request = null; };
  if (request?.view === 'project' && target && !agentWorkspaceDescriptorRole('project', target.role?.id)) drop();
  if (request && !fresh && (!target || !agentWorkspaceDescriptorRole(request.view, target.role?.id))) { drop(); target = undefined; }
  if (request && !target) {
    const lead = coordinator();
    c.innerHTML = `<div class="split global-agents agsplit pad-off">${globalAgentsControls()}${page(`<p role="alert">${esc(GLOBAL_AGENT_UNAVAILABLE)}</p>`)}</div>`;
    $('.agents-settings', c).onclick = () => goGlobalTab('settings');
    $('.agents-back', c).hidden = !lead;
    $('.agents-back', c).onclick = () => agentsOpen(lead.agent_id);
    return;
  }
  if (asked && !target && !staleShell && !toWatcher) say(GLOBAL_AGENT_UNAVAILABLE);
  const linkedView = ['calendar', 'tables'].includes(linkedWorkspace) ? null : linkedWorkspace;
  agentWorkspaceRequest = request;
  agentWorkspaceApplied = JSON.stringify(request || null);
  const noAgents = '<p class="muted" role="status">No agents are available.</p>';
  const first = target || coordinator() || (workspaceShell(GLOBAL_WORKSPACE_TERMINAL) ? GLOBAL_WORKSPACE_TERMINAL : null);
  if (first) {
    if (typeof mountPhoneWorkspace === 'function') mountPhoneWorkspace(root);
    select(first, request?.view || opening?.view || linkedView);
    if (linkedFocus) root.phoneReveal?.(true);
    else if (!fresh && !linkedView) root.phoneReveal?.(!!first.agent_id && history.state?.phoneWork === first.agent_id);
    if (toWatcher && !opening) void root.openWatcher();
  } else pane.innerHTML = noAgents;
  const firstVersion = selectionVersion;
  agentWorkspaceRequest = null;
  const onModeChanged = () => {
    if (!current()) return;
    const had = hasWorkspaceShell(), before = selectionVersion;
    paintShellEntry();
    if (had !== hasWorkspaceShell()) {
      if (had && selected === GLOBAL_WORKSPACE_TERMINAL) {
        const lead = coordinator();
        selected = null;
        if (lead) select(lead); else { disposeChat(); pane.innerHTML = noAgents; }
      } else if (savedShell && selectionVersion === firstVersion) select(GLOBAL_WORKSPACE_TERMINAL);
      paintSelection();
    }
    if (selectionVersion !== before) return;
    const agent = agents.find(a => a.agent_id === selected);
    if (!agent || gated || pane.dataset.agentPane !== 'on') return;
    disposeChat();
    mountAgentView(pane, agent, {isCurrent: () => current() && selected === agent.agent_id});
  };
  document.addEventListener('agent-mode-changed', onModeChanged);
  globalModeUnsubscribe = () => document.removeEventListener('agent-mode-changed', onModeChanged);
}
