// Cards are drawn from /root/connectors entries of kind `contract` (qorqut.extension_connections); every action is one
// POST to /root/connections/<id>, answered with the entry as it then is.
const extensionCards = (() => {
  const ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 3v4M15 3v4M7 7h10v4a5 5 0 0 1-10 0z"/><path d="M12 16v5"/></svg>';
  const tone = (label, tone) => ({label, tone});
  const STATUS = {not_set_up: tone('Not set up', 'idle'), setting_up: tone('Setting up', 'warn'), ready: tone('Ready', 'ok'),
    needs_attention: tone('Needs attention', 'warn'), unsupported: tone('Not available', 'idle'), not_installed: tone('Not installed', 'idle')};
  const UNKNOWN = tone('Unknown', 'idle');
  const UNREACHED = 'Qorqbot did not answer. It may be restarting. This card is checked again until it answers.';
  const PAIRING_EVERY = 5000; // ms
  const status = item => STATUS[item.status] || UNKNOWN; const kind = item => item.setup?.kind || null;
  // The server decides (`can_set_up`); nothing is offered while a change waits for a restart.
  const usable = item => !!item.setup && item.can_set_up === true && !item.restarting;

  // Extension assets load after this script, so the panel is looked up when a card is drawn or its button pressed.
  const PANELS = new Map();
  function registerConnectionPanel(id, panel) {
    if (typeof id !== 'string' || !/^[a-z][a-z0-9_-]{0,63}$/.test(id) || PANELS.has(id)
        || !panel || typeof panel.label !== 'string' || !panel.label.trim() || typeof panel.mount !== 'function')
      throw new Error('Invalid or duplicate connection panel');
    PANELS.set(id, {label: panel.label, mount: panel.mount});
    if (typeof document !== 'undefined' && typeof CustomEvent === 'function')
      document.dispatchEvent(new CustomEvent('extension-panel-registered', {detail: {id}}));
  }
  const connectionPanel = id => PANELS.get(id) || null;
  const panelStep = item => {
    const panel = item.status === 'ready' && connectionPanel(item.id); return panel ? {kind: 'panel', label: panel.label} : null;
  };

  const path = id => `/root/connections/${encodeURIComponent(id)}`; const action = name => () => ({action: name});
  const versioned = name => version => ({action: name, version});
  const remove = drop => () => ({action: 'remove', delete_data: drop});
  const request = {
    start: action('start'), cancel: action('cancel'), disconnect: action('disconnect'), refresh: action('refresh'),
    accept: values => ({action: 'accept', values}),
    signIn: action('sign_in'), signInFinish: code => ({action: 'sign_in_finish', values: {code}}),
    switch: (agentId, on) => ({action: 'switch', agent_id: agentId, on}),
    install: versioned('install'), update: versioned('update'),
    remove: remove(false), 'remove-delete': remove(true),
  };
  const quiet = (kind, label) => ({kind, label, quiet: true});
  const downloads = item => (item.offers || []).map(({action, version}) => action === 'remove' ? quiet('remove-choose', 'Remove')
    : {kind: action, label: action === 'update' ? `Update to ${version}` : 'Install', version});

  const fieldsAtStart = item => Array.isArray(item.setup?.fields) && item.setup.fields.length > 0;
  // 'key' opens the fields form, 'sign-in' leaves for the service, 'disconnect-choose' asks before 'disconnect'.
  function steps(item) {
    if (!usable(item)) return [];
    const type = kind(item), state = item.status, signIn = item.setup.sign_in === true;
    const disconnect = quiet('disconnect-choose', 'Disconnect'), cancel = quiet('cancel', 'Cancel');
    if (type === 'pairing') {
      const label = item.id === 'imessage' ? 'Turn on' : 'Link a phone'; // iMessage has no phone to link
      if (state === 'ready') return [disconnect];
      if (state === 'setting_up') return [cancel];
      if (state === 'needs_attention') return [{kind: 'start', label: 'Try again'}];
      if (state !== 'not_set_up') return [];
      return fieldsAtStart(item) ? [{kind: 'key', label: 'Set up'}, quiet('start', label)] : [{kind: 'start', label}];
    }
    if (type === 'sign-in' && !signIn)
      return state === 'ready' || state === 'needs_attention' ? [disconnect] : state === 'setting_up' ? [cancel] : [];
    if (type !== 'key') return [];
    if (state === 'ready') return [disconnect];
    const open = signIn ? [{kind: 'sign-in', label: 'Sign in'}, quiet('key', 'Paste a key')]
      : [{kind: 'key', label: state === 'needs_attention' ? 'Try again' : 'Set up'}];
    return state === 'setting_up' ? [...open, cancel] : open;
  }
  function note(item) {
    if (item.note) return {text: item.note, tone: ['needs_attention', 'setting_up'].includes(item.status) ? 'warn' : 'info'};
    const type = kind(item);
    if (!usable(item) || (type !== 'sign-in' && type !== 'pairing') || item.status === 'ready') return null;
    if (item.setup.guide_intro) return {text: item.setup.guide_intro, tone: 'info'};
    return type === 'sign-in' ? {text: 'Setting this up from Qorqbot is not available yet.', tone: 'info'} : null;
  }
  const switches = item => !usable(item) ? [] : (item.agents || []).map(agent =>
    ({agentId: agent.agent_id, name: agent.name, on: !!agent.on, waiting: !!agent.on && !agent.in_effect}));
  const linked = item => kind(item) === 'pairing' && item.status === 'ready' && item.id !== 'imessage' ? 'Linked' : null;
  const pairingPolls = item => usable(item) && kind(item) === 'pairing' && item.status === 'setting_up';

  const noteHtml = (text, esc) => esc(text).replace(/`([^`]+)`/g, '<code>$1</code>');
  const paragraph = (tone, html, attribute = '') => `<p class="cx-note" data-tone="${tone}"${attribute}>${html}</p>`;
  const question = (item, esc, name, text, choices) => `<div class="cx-key" data-ext-ask="${name}" data-cx-id="${esc(item.id)}" hidden>${paragraph('info', esc(text))}
      <div class="cx-key-actions">${choices.map(([choice, label], i) => `<button type="button" class="${i ? 'btn-line' : 'btn-main'} btn-sm" data-ext-action="${choice}" data-cx-id="${esc(item.id)}">${esc(label)}</button>`).join('')}
      <button type="button" class="btn-line btn-sm" data-ext-ask-cancel>Close</button></div></div>`;
  function questions(item, esc) {
    const disconnect = steps(item).some(step => step.kind === 'disconnect-choose')
      ? question(item, esc, 'disconnect', `Disconnect ${item.name}? Your agents can’t use it until you set it up again.`, [['disconnect', 'Disconnect']]) : '';
    if (!(item.offers || []).some(offer => offer.action === 'remove')) return disconnect;
    return disconnect + question(item, esc, 'remove', 'Qorqbot restarts once. Projects, tables and records it created stay.',
      [['remove', 'Remove'], ['remove-delete', 'Remove and delete its data']]);
  }
  function form(item, esc) {
    const wanted = kind(item) === 'key' || (kind(item) === 'pairing' && item.status === 'not_set_up' && fieldsAtStart(item));
    if (!wanted || !usable(item) || item.status === 'ready') return '';
    const fields = (item.setup.fields || []).map(field => `<label><span>${esc(field.label)}</span>
        <input type="${field.secret ? 'password' : 'text'}" name="${esc(field.id)}" autocomplete="off" spellcheck="false" required></label>`).join('');
    return `<form class="cx-key" data-ext-form="${esc(item.id)}" hidden>${fields}
      <div class="cx-key-actions"><button type="submit" class="btn-main btn-sm">Save</button><button type="button" class="btn-line btn-sm" data-ext-form-cancel>Close</button></div>
      <p class="cx-note" data-ext-error role="alert" hidden></p></form>`;
  }
  function agentRows(item, esc) {
    const rows = switches(item).map(row => `<label class="cx-ext-agent">
        <input type="checkbox" data-ext-switch data-cx-id="${esc(item.id)}" data-agent-id="${esc(row.agentId)}"${row.on ? ' checked' : ''}>
        <span>${esc(row.name)}</span>${row.waiting ? '<span class="cx-ext-wait">On once it is ready</span>' : ''}</label>`);
    return rows.length ? `<div class="cx-ext-agents" data-ext-agents>${rows.join('')}</div>` : '';
  }
  // `image` is an object URL of the code's PNG. `setup.link` (in `refresh` answers) replaces a code, and only http(s) is linked.
  function pairing(item, esc, image) {
    const word = linked(item); if (word) return paragraph('info', esc(word), ' data-ext-linked');
    if (!pairingPolls(item)) return '';
    const link = item.setup.link, address = typeof link === 'string' && /^https?:\/\/[^/\s]/i.test(link) ? link : '';
    const target = address ? `${paragraph('info', esc('Open this link on the device that has Telegram and press Start.'), ' data-ext-pair-said')}
      <a class="cx-pair-link" data-ext-pair-link="${esc(item.id)}" href="${esc(address)}" target="_blank" rel="noopener noreferrer">${esc('Open in Telegram')}</a>` : '';
    const code = typeof image === 'string' && image.startsWith('blob:')
      ? `<img class="cx-pair-code" data-ext-pair-image="${esc(item.id)}" src="${esc(image)}" alt="Code to scan with your phone" width="192" height="192">`
      : address ? '' : paragraph('info', esc('Waiting for the code…'), ' data-ext-pair-wait');
    return `<div class="cx-pair" data-ext-pair="${esc(item.id)}">${code}${target}</div>`;
  }
  function render(item, {esc, image = null}) {
    const shown = status(item), told = note(item), panel = panelStep(item);
    const buttons = [...steps(item), ...(panel ? [panel] : []), ...downloads(item)].map(step => {
      const look = step.quiet || step.kind === 'panel' ? 'btn-line' : 'btn-main';
      const version = step.version ? ` data-ext-version="${esc(step.version)}"` : '';
      return `<button type="button" class="${look} btn-sm" data-ext-action="${esc(step.kind)}" data-cx-id="${esc(item.id)}"${version}${step.kind === 'panel' ? ' aria-expanded="false"' : ''}>${esc(step.label)}</button>`;
    }).join('');
    const body = [
      told && paragraph(told.tone, noteHtml(told.text, esc)),
      item.result && paragraph(item.failed ? 'warn' : 'info', noteHtml(item.result, esc), ' data-ext-result'),
      pairing(item, esc, image), form(item, esc), questions(item, esc), agentRows(item, esc),
      panel && `<div class="cx-ext-panel" data-ext-panel="${esc(item.id)}" hidden></div>`,
    ].filter(Boolean).join('');
    const title = `<h3>${esc(item.name)}</h3><span class="cx-status" data-tone="${shown.tone}">${esc(shown.label)}</span>`;
    const search = [item.name, item.summary, shown.label].join(' ').toLowerCase();
    return `<div class="cx-row" data-cx-card="${esc(item.id)}" data-cx-contract data-tone="${shown.tone}" data-search="${esc(search)}">
      <span class="cx-icon">${ICON}</span>
      <div class="cx-row-main"><div class="cx-row-title">${title}</div><p class="cx-row-does">${esc(item.summary)}</p>${body}</div>
      <div class="cx-row-action">${buttons}</div></div>`;
  }

  // Only the tab that started a sign-in holds the extension's id, so only it finishes it.
  const SIGN_IN = 'qorqut-sign-in';
  const flag = {
    get: () => { try { return sessionStorage.getItem(SIGN_IN); } catch { return null; } },
    set: id => { try { if (id) sessionStorage.setItem(SIGN_IN, id); else sessionStorage.removeItem(SIGN_IN); } catch { /* private mode */ } },
  };
  let finished = null; const send = async (id, body) => coreData(await post(path(id), body));
  async function startSignIn(id) {
    const answer = await send(id, request.signIn()); const target = typeof answer?.open_url === 'string' ? answer.open_url : '';
    if (!/^https?:\/\/[^/]/i.test(target)) throw new Error('Signing in could not be started. Paste a key instead.');
    flag.set(id);
    window.location.assign(target);
  }
  // The address is cleaned of `?code=` before anything is sent.
  async function finishSignInFromAddress() {
    const id = flag.get(); if (!id) return null;
    const address = new URL(window.location.href), code = address.searchParams.get('code'); if (!code) return null;
    flag.set(null); address.searchParams.delete('code'); address.searchParams.delete('state');
    window.history.replaceState(window.history.state, '', address.pathname + address.search + address.hash);
    try {
      finished = {id, entry: await send(id, request.signInFinish(code))};
    } catch (failure) { finished = {id, failure: failure?.message || 'Signing in did not finish. Try again.'}; }
    document.dispatchEvent(new CustomEvent('extension-sign-in-finished', {detail: finished})); return finished;
  }
  function takeSignInResult() {
    const result = finished; finished = null; return result;
  }
  return {UNREACHED, PAIRING_EVERY, status, steps, downloads, note, switches, path, request, linked, pairingPolls, render,
    startSignIn, finishSignInFromAddress, takeSignInResult, registerConnectionPanel, connectionPanel, panelStep};
})();
if (typeof window !== 'undefined') {
  window.registerConnectionPanel = extensionCards.registerConnectionPanel;
  if (typeof post === 'function') void extensionCards.finishSignInFromAddress();
}
if (typeof module !== 'undefined') module.exports = extensionCards;
