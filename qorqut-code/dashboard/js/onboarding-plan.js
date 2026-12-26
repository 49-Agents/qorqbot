const onboardingPlan = (() => {
  // Step ids of earlier versions, by the step where their saved progress continues.
  const RETIRED = {
    focus: ['start', 'terminal', 'managed-start'],
    chat: ['projects', 'signoffs', 'settings', 'privacy', 'connect-overview', 'browser-setup', 'attention', 'activity', 'calendar',
      'learning', 'context', 'connectors', 'connect-more', 'journal'],
  };
  function resumeIndex(steps, saved) {
    if (saved?.status !== 'in_progress') return 0;
    const find = id => steps.findIndex(step => step.id === id);
    let index = find(saved.step);
    for (const [next, retired] of Object.entries(RETIRED)) if (index < 0 && retired.includes(saved.step)) index = find(next);
    return Math.max(index, 0);
  }

  const clientReady = item => !!(item?.installed && item.signed_in);
  // `clients`: GET /root/agent-clients, `options`: GET /root/agents/<id>/chat/options; both null when unreadable.
  // state: ready | none (no client ready) | chosen (the agent's client is not). Unreadable never blocks the hello.
  function helloReadiness(clients, options = null) {
    if (!clients || typeof clients !== 'object') return {state: 'ready', client: ''};
    if (!clientReady(clients.claude) && !clientReady(clients.codex)) return {state: 'none', client: ''};
    const chosen = ['claude', 'codex'].includes(options?.effective_client) ? options.effective_client : '';
    return {state: chosen && !clientReady(clients[chosen]) ? 'chosen' : 'ready', client: chosen};
  }

  const NAMES = {claude: 'Claude Code', codex: 'Codex'};
  const problem = item => !item?.installed ? 'isn’t installed' : !item.signed_in ? 'isn’t signed in' : 'isn’t ready';
  function helloMissing(clients, readiness, agent = 'Ordubashy') {
    if (!readiness || !clients || typeof clients !== 'object') return '';
    const {state, client} = readiness;
    if (state === 'none')
      return `${agent} needs Claude Code or Codex to answer, and neither is ready: Claude Code ${problem(clients.claude)}, and Codex ${problem(clients.codex)}. Open Settings > Agents to fix one, then come back and say hello.`;
    if (state !== 'chosen' || !NAMES[client]) return '';
    const name = NAMES[client], other = NAMES[client === 'claude' ? 'codex' : 'claude'];
    return `${agent} is set to use ${name}, and ${name} ${problem(clients[client])}. Open Settings > Agents to fix it, or switch ${agent} to ${other} there, then say hello.`;
  }

  const stepsFor = (steps, terminals) => terminals ? steps.map(step => step.terminals ? {...step, ...step.terminals} : step) : steps;
  const helloLive = chat => chat?.session?.state === 'live' && chat.session.can_send === true;

  // Esc leaves, Tab cycles through tour.focusables(); returns 'exit', 'tab' or 'pass' (key untouched).
  function handleKey(event, tour) {
    if (event.key === 'Escape') {
      event.preventDefault(); event.stopImmediatePropagation(); tour.exit();
      return 'exit';
    }
    const list = event.key === 'Tab' ? tour.focusables() : [];
    if (!list.length) return 'pass';
    const next = list.indexOf(tour.active) + (event.shiftKey ? -1 : 1);
    event.preventDefault();
    list[(next + list.length) % list.length].focus();
    return 'tab';
  }
  return {resumeIndex, helloReadiness, helloMissing, clientReady, stepsFor, helloLive, handleKey};
})();
if (typeof module !== 'undefined') module.exports = onboardingPlan;
