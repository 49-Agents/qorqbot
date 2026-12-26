// The Chat panel of an agent that runs in a terminal (session.execution === 'terminal'); other sessions keep js/agent-runtime.js.
const agentTerminalView = (() => {
  const on = () => typeof agentMode !== 'undefined' && agentMode.terminals();
  const isTerminal = session => !!session && session.execution === 'terminal';

  function toggleHtml(terminal = false) {
    const tab = (data, name, pressed, path) => `<button type="button" class="ttab" ${data} aria-label="${name}" aria-pressed="${pressed}" ${pressed ? 'disabled' : ''}><svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${path}"/></svg></button>`;
    return `<div class="gchat-view-toggle" role="group" aria-label="Agent view">
    ${tab('data-chat-return', 'Chat', !terminal, 'M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z')}
    ${tab('data-terminal', 'Terminal', terminal, 'm4 17 6-6-6-6M12 19h8')}
  </div>`;
  }

  function startHint(session, label) {
    const commands = Array.isArray(session?.launch_commands) ? session.launch_commands.filter(item => typeof item === 'string' && item) : [];
    return commands.length ? `Open the terminal (>_) and run ${commands.join(' or ')} to start ${label}` : `Start or resume ${label} in Terminal`;
  }

  function summary(session, label, viewing = true) {
    const as = (key, line = '') => ({key, line});
    if (!session) return as('loading');
    const {state, reason} = session, live = state === 'live';
    if (live && session.can_send && !viewing) return as('starting');
    if (reason === 'capture_disabled') return as('disabled');
    if (live) return as(reason === 'binding_not_ready' || reason === 'capture_not_ready' ? 'starting' : session.working ? 'working' : 'live');
    if (reason === 'unsupported_runtime') return as('offline');
    return as('offline', ['other_conversation', 'selection_required', 'registering'].includes(reason)
      ? 'Connecting to the conversation in Terminal…' : `${startHint(session, label)}.`);
  }
  // an empty conversation already gives the offline direction in the middle of the pane
  const sessionLineText = (current, hint) => hint.text && current.key === 'offline' ? '' : current.line;

  function emptyState(session, label, key, openTerminal) {
    const text = key === 'live' || key === 'working' ? 'Your agent conversation appears here.'
      : key === 'starting' ? 'Connecting…' : key === 'disabled' ? 'Chat unavailable.' : null;
    if (text) return {text, action: null};
    return {text: `${startHint(session, label)}. Its conversation will appear here.`, action: openTerminal ? {key: 'terminal', label: 'Open terminal'} : null};
  }

  function unavailableText(session, label, ctx = {}) {
    if (ctx.finished) return 'This chat is no longer available.';
    if (ctx.paired) return `Close the side conversation to message ${label}.`;
    if (!session) return 'Loading the conversation…';
    if (session.reason === 'capture_disabled') return 'Chat is unavailable.';
    return session.state === 'live' ? `Connecting to ${label}…` : `Not running. Start ${label} in its Terminal first.`;
  }

  const REFUSALS = {
    terminal_offline: 'Not running. Start or resume it in Terminal, then send again.',
    terminal_changed: 'Not delivered. Check the agent and try again.',
    terminal_required: 'This command runs only in the agent’s Terminal. Open Terminal and run it there.',
    terminal_present: 'The agent’s Terminal is still running. Close it, then send again.',
    terminal_mode_off: 'Agents run as managed sessions on this installation.',
    runtime_switching: 'Agents are being switched. Try again in a minute.',
    unsupported_runtime: 'This agent can’t take messages here.',
  };
  const refusalText = (session, code) => isTerminal(session) ? REFUSALS[code] || null : null;

  // menus that only a terminal can show are offered there instead of being refused
  const catalog = commands => commands.map(item => item.where === 'unavailable' ? {...item, where: 'terminal'} : item);
  function opensTerminal(item, text, provider) {
    if (item?.where !== 'terminal') return false;
    // Claude Code's `/model <name>` switches at once; only a bare `/model` opens a menu
    return !(provider === 'claude' && item.name.toLowerCase() === '/model' && /^\/\S+\s+\S/.test(String(text).trim()));
  }
  function finishInTerminal(slash, text, session, label, openTerminal, tell) {
    if (!isTerminal(session) || typeof openTerminal !== 'function' || !opensTerminal(slash, text, session.provider || 'claude')) return false;
    tell?.(`Finish ${slash.name} in ${label}’s Terminal.`);
    openTerminal();
    return true;
  }

  // memo.managed remembers the last mode reported to options.onExecution
  function syncChat(root, session, options, memo) {
    if (!session) return;
    const managed = !isTerminal(session), toggle = root.querySelector('.gchat-view-toggle');
    if (toggle) toggle.hidden = managed;
    if (memo.managed === managed) return;
    memo.managed = managed;
    options.onExecution?.(managed);
  }

  // Keeps Chat and Terminal mounted across toggles; opts: {terminal: {key, base}, isCurrent(), onTerminalStatus(status), view}.
  function mountView(pane, agent, opts, deps) {
    let chat = null, closeTerminal = null, disposed = false, managed = false;
    const chatHost = document.createElement('div'), terminalHost = document.createElement('div');
    for (const host of [chatHost, terminalHost]) { host.className = 'gchat-view-host'; host.hidden = true; }
    pane.replaceChildren(chatHost, terminalHost);
    // once on entry, not on every return to this agent's warm Chat
    if (typeof teardownTerm === 'function') teardownTerm();
    const current = () => !disposed && (!opts.isCurrent || opts.isCurrent());
    const key = String(opts.terminal?.key ?? agent.agent_id ?? ''), base = opts.terminal?.base ?? `/root/terminal/${encodeURIComponent(key)}`;
    const dropTerminal = () => { closeTerminal?.(); closeTerminal = null; };
    const showChat = () => {
      if (!current()) return;
      terminalHost.hidden = true;
      chatHost.hidden = false;
      if (chat) return;
      const agentId = String(agent.agent_id ?? '');
      chat = deps.mountChat(chatHost, agent, {
        openTerminal: showTerminal,
        onExecution: on => {
          managed = on === true;
          if (!managed) return;
          dropTerminal();
          terminalHost.replaceChildren();
          if (!terminalHost.hidden) showChat();
        },
        openReference: ref => deps.openReference(ref, {agentId, isCurrent: () => current() && !chatHost.hidden}),
      });
    };
    // refresh replaces the viewer; an ordinary toggle keeps its renderer and stream
    const showTerminal = (refresh = false) => {
      if (!current()) return;
      if (managed) return showChat();
      chatHost.hidden = true;
      terminalHost.hidden = false;
      if (closeTerminal && !refresh) return;
      closeTerminal?.();
      terminalHost.innerHTML = `<div class="gchat-terminal"><div class="gchat-top"><span class="gchat-name">${esc(agent.display_name || agent.name)}</span><span class="gchat-status">Terminal</span></div><div class="gchat-session-switch">${toggleHtml(true)}</div><div class="gchat-terminal-host"></div></div>`;
      terminalHost.querySelector('[data-chat-return]').onclick = () => showChat();
      const shown = terminalHost.querySelector('.gchat-status');
      closeTerminal = mountTerminal(key, terminalHost.querySelector('.gchat-terminal-host'), status => {
        shown.textContent = status === 'ended' ? 'Terminal exited' : status === 'disconnected' ? 'Terminal disconnected' : 'Terminal';
        opts.onTerminalStatus?.(status);
      }, base);
    };
    // also cleans up when navigation removes the hosts without disposing the view
    const watcher = setInterval(() => { if (!chatHost.isConnected || !terminalHost.isConnected || !current()) view.dispose(); }, 2000);
    const openInChat = open => {
      if (!current()) return false;
      showChat();
      return open() ?? false;
    };
    const view = {
      showChat, showTerminal,
      selectPairedSource(source, generation, onUnavailable, onReference, onBack) {
        if (disposed || !opts.isCurrent?.()) return false;
        if (chatHost.hidden) showChat();
        if (!chat || chatHost.hidden) return false;
        return chat.selectPairedSource?.(source, generation, onUnavailable, onReference, onBack) ?? false;
      },
      clearPairedSource: generation => chat?.clearPairedSource?.(generation) ?? false,
      pairedCanLeave: () => chat?.pairedCanLeave?.() ?? true,
      // false while a record thread cannot be left
      openSession: item => openInChat(() => chat?.openSession(item)),
      showMainChat: () => openInChat(() => chat?.showMainChat()),
      dispose() {
        if (disposed) return;
        disposed = true;
        clearInterval(watcher);
        chat?.dispose();
        chat = null;
        dropTerminal();
        chatHost.remove();
        terminalHost.remove();
        deps.release(view);
      },
    };
    deps.adopt(view);
    (opts.view === 'terminal' ? showTerminal : showChat)();
    return view;
  }

  return {on, isTerminal, toggleHtml, startHint, summary, sessionLineText, emptyState, unavailableText, refusalText, REFUSAL_CODES: Object.keys(REFUSALS),
    catalog, opensTerminal, finishInTerminal, syncChat, mountView};
})();
if (typeof module !== 'undefined') module.exports = agentTerminalView;
