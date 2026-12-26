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

  // The "Private by design" box of the sign-in screen and the welcome card.
  const privateNote = `<p class="onboarding-private"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l7.5 3v5.5c0 4.6-3.2 8.3-7.5 9.5-4.3-1.2-7.5-4.9-7.5-9.5V6z"/><path d="M8.8 12.2l2.2 2.2 4.3-4.6"/></svg><span><b>Private by design.</b> Your work stays on this computer. Qorqbot only knows your email and that it is in use.</span></p>`;

  // The first-run form's tool choices: id, name, small text.
  const TOOLS = [['gmail', 'Gmail'], ['google-calendar', 'Google Calendar'], ['outlook', 'Outlook', 'Email and calendar'], ['slack', 'Slack'],
    ['whatsapp', 'WhatsApp'], ['telegram', 'Telegram'], ['google-drive', 'Google Drive'], ['notion', 'Notion']];
  // The owner's answers as their first Chat message to Ordubashy; an empty answer leaves its line out.
  function firstMessage({name, work, tools = [], other, todo} = {}) {
    const line = value => String(value ?? '').replace(/\s+/g, ' ').trim();
    const connect = [...TOOLS.filter(([id]) => tools.includes(id)).map(tool => tool[1]), line(other)].filter(Boolean).join(', ');
    const list = String(todo ?? '').replace(/^(\s*\n)+/, '').trimEnd();
    const lines = [line(name) && `Name: ${line(name)}`, line(work) && `What I do: ${line(work)}`, connect && `Tools to connect: ${connect}`,
      list && `My todo list:\n${list}`].filter(Boolean);
    return lines.length ? `Hi, help me get set up.\n\n${lines.join('\n')}` : 'Hi, help me get set up. I skipped the questions for now.';
  }
  const hasWritten = chat => (chat?.entries || []).some(entry => entry.speaker === 'user') || (chat?.inputs || []).some(item => item.origin === 'owner');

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
  return {resumeIndex, helloReadiness, helloMissing, clientReady, stepsFor, helloLive, hasWritten, handleKey, firstMessage, privateNote, TOOLS};
})();
if (typeof module !== 'undefined') module.exports = onboardingPlan;
