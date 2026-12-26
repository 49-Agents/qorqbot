const agentTrustRow = (() => {
  const ROUTE = '/root/agent-trust';
  const START = 'Open the agent, switch to its Terminal with the terminal icon above Chat, and run claude there. An agent that is not running receives nothing until it is started.';
  const ON = 'On. Each agent’s own folder is marked as trusted in Claude Code, so it opens straight into the session. Claude Code can still ask you to trust a larger folder around an agent, such as the git repository it sits in; you decide that in the terminal.';
  const OFF = 'Off. The first time an agent starts in its folder, Claude Code asks whether to trust it.';
  const DEFAULTS = {
    read: async () => coreData(await api(ROUTE)),
    revoke: async () => coreData(await post(ROUTE, {granted: false})),
    consent: () => agentStart.consent(),
    isActive: () => typeof agentMode !== 'undefined' && agentMode.terminals(),
  };

  // `trust` is the server's {granted} or null while unknown; `failed`: the read failed for a route that exists.
  function rows(trust, failed = false) {
    let help = 'Checking…', action = null;
    if (failed) { help = 'Could not read this setting.'; action = {id: 'retry', label: 'Try again'}; }
    else if (trust) {
      help = trust.granted ? ON : OFF;
      action = trust.granted ? {id: 'revoke', label: 'Turn off'} : {id: 'grant', label: 'Turn on'};
    }
    return [
      {id: 'start', label: 'Starting an agent', help: START, keywords: 'start launch terminal claude restart', action: null},
      {id: 'trust', label: 'Trusted agent folders', keywords: 'trust consent hooks prompts folder security', help, action},
    ];
  }

  const rowHtml = ({id, label, help, keywords, action}) => `<div class="st-row" data-atr-row="${esc(id)}" data-search="${esc(`${label} ${help} ${keywords}`.toLowerCase())}">
    <div class="st-row-text"><div class="st-label">${esc(label)}</div><div class="st-help">${esc(help)}</div></div>
    <div class="st-control">${action ? `<button type="button" class="btn-line btn-sm" data-atr-action="${esc(action.id)}">${esc(action.label)}</button>` : ''}</div></div>`;

  function mount(container, options = {}) {
    const use = name => options[name] || DEFAULTS[name];
    const read = use('read'), revoke = use('revoke'), consent = use('consent'), isActive = use('isActive');
    let seq = 0, trust = null, failed = false, missing = false, busy = false, stopped = false;
    const live = () => !stopped && container.isConnected;
    const paint = () => {
      const show = isActive() && !missing;
      container.style.display = show ? '' : 'none';
      container.innerHTML = show ? rows(trust, failed).map(rowHtml).join('') : '';
      options.onChange?.();
    };
    async function refresh() {
      if (!isActive()) return paint();
      const mine = ++seq, stale = () => mine !== seq || !live();
      try {
        const next = await read();
        if (stale()) return;
        trust = next; failed = missing = false;
      } catch (error) {
        if (stale()) return;
        if ([404, 405].includes(error?.httpStatus)) missing = true; else failed = true;
      }
      paint();
    }
    container.addEventListener('click', async event => {
      const button = event.target.closest('[data-atr-action]');
      if (!button || busy) return;
      const action = button.dataset.atrAction;
      if (action === 'retry') { failed = false; trust = null; paint(); }
      else {
        busy = true; button.disabled = true;
        try { await (action === 'revoke' ? revoke() : consent()); }
        catch (error) { say(error.message, {at: container, error: true}); }
        busy = false;
      }
      void refresh();
    });
    const unlisten = () => document.removeEventListener('agent-mode-changed', onMode);
    const onMode = () => { if (live()) void refresh(); else unlisten(); };
    document.addEventListener('agent-mode-changed', onMode);
    paint();
    void refresh();
    return {refresh, stop: () => { stopped = true; unlisten(); }};
  }

  return {rows, mount, START, ON, OFF};
})();
if (typeof module !== 'undefined') module.exports = agentTrustRow;
