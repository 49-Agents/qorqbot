// The Connections card of an extension that follows the contract: drawn from its entry in /root/connectors (`kind`
// `contract`, shaped by qorqut.extension_connections), with no copy written for it here. It shows the name, summary,
// status with its note, the set-up step and an on/off switch per agent. Set-up kinds `none` and `key` are set up here;
// `sign-in` and `pairing` show their status and the first paragraph of their set-up guide (`setup.guide_intro`), or say that the
// step is not available yet. A `pairing` extension whose manifest lists `setup.fields` takes them on the card first, in
// the same form a key's values are typed in, and shows its code once they are saved. A `sign-in` extension that has no key form (its sign-in is made by Ordubashy, not here) offers
// Disconnect when it is ready or needs attention and Cancel while it is being set up. A `key` extension whose manifest
// has `setup.sign_in` offers two ways in: "Sign in" (the owner's browser goes to the service and comes back to the dashboard
// with `?code=`, which the tab that started it hands over) and "Paste a key". Every action is one POST to
// /root/connections/<id>, answered with the entry as it is then. A typed value is posted once and never shown again.
// A downloadable extension also has the owner's own Install, Update and Remove from its `offers`; his click is the
// approval. Remove opens the same two choices as the card for Ordubashy's ask, and Disconnect asks once more in the same way.
// While its change waits for the restart
// the card says so (`result`), and after the restart it shows what happened.
const extensionCards = (() => {
  const icon = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 3v4M15 3v4M7 7h10v4a5 5 0 0 1-10 0z"/><path d="M12 16v5"/></svg>';
  const STATUS = {
    not_set_up: {label: 'Not set up', tone: 'idle'}, setting_up: {label: 'Setting up', tone: 'warn'},
    ready: {label: 'Ready', tone: 'ok'}, needs_attention: {label: 'Needs attention', tone: 'warn'},
    unsupported: {label: 'Not available', tone: 'idle'}, not_installed: {label: 'Not installed', tone: 'idle'},
  };
  const UNKNOWN = {label: 'Unknown', tone: 'idle'};
  const NOT_YET = 'Setting this up from Qorqbot is not available yet.';
  const UNREACHED = 'Qorqbot did not answer. It may be restarting. This card is checked again until it answers.';
  const REMOVE_AFTER = 'Qorqbot restarts once. Projects, tables and records it created stay.';
  const status = item => STATUS[item.status] || UNKNOWN;
  const kind = item => item.setup?.kind || null;
  // Whether set-up can work, decided by the server (`can_set_up`): a refused folder or code part only shows its note.
  // Nothing is offered on a card while its change waits for Qorqbot to restart.
  const usable = item => !!item.setup && item.can_set_up === true && !item.restarting;
  // An extension may draw a panel of its own on its card (WhatsApp's "Chat privacy"): one more button with the panel's
  // label, and the panel inside the card. Its asset registers the panel, and assets load after this script, so a card
  // decides the button when it is drawn and the panel is looked up when the button is pressed (js/connectors.js).
  // Modelled on js/conversation.js's reference readers.
  const PANELS = new Map();
  function registerConnectionPanel(id, panel) {
    if (typeof id !== 'string' || !/^[a-z][a-z0-9_-]{0,63}$/.test(id) || PANELS.has(id)
        || !panel || typeof panel.label !== 'string' || !panel.label.trim() || typeof panel.mount !== 'function')
      throw new Error('Invalid or duplicate connection panel');
    PANELS.set(id, {label: panel.label, mount: panel.mount});
    // The card may be drawn already: the Connections panel reads its list again when this fires.
    if (typeof document !== 'undefined' && typeof CustomEvent === 'function')
      document.dispatchEvent(new CustomEvent('extension-panel-registered', {detail: {id}}));
  }
  // The panel an extension registered, if any.
  const connectionPanel = id => PANELS.get(id) || null;
  // The button that opens it: only a ready extension has one, because only then can the panel be used.
  const panelStep = item => {
    const panel = item.status === 'ready' ? connectionPanel(item.id) : null;
    return panel ? {kind: 'panel', label: panel.label} : null;
  };
  // The requests the card sends (the shapes of qorqut.extension_connections.parse_action).
  const path = id => `/root/connections/${encodeURIComponent(id)}`;
  const request = {
    start: () => ({action: 'start'}), cancel: () => ({action: 'cancel'}), disconnect: () => ({action: 'disconnect'}),
    refresh: () => ({action: 'refresh'}),
    accept: values => ({action: 'accept', values}),
    signIn: () => ({action: 'sign_in'}), signInFinish: code => ({action: 'sign_in_finish', values: {code}}),
    switch: (agentId, on) => ({action: 'switch', agent_id: agentId, on}),
    install: version => ({action: 'install', version}), update: version => ({action: 'update', version}),
    remove: () => ({action: 'remove', delete_data: false}), 'remove-delete': () => ({action: 'remove', delete_data: true}),
  };
  // The owner's own downloads, from the entry's offers. 'remove-choose' opens the two removal choices.
  function downloads(item) {
    return (item.offers || []).map(offer => offer.action === 'remove'
      ? {kind: 'remove-choose', label: 'Remove', quiet: true}
      : {kind: offer.action, label: offer.action === 'update' ? `Update to ${offer.version}` : 'Install', version: offer.version});
  }
  // A question on the card, opened by its '-choose' button in place of that button: what it means, the choices, and Close.
  const question = (item, esc, name, text, choices) => `<div class="cx-key" data-ext-ask="${name}" data-cx-id="${esc(item.id)}" hidden><p class="cx-note" data-tone="info">${esc(text)}</p>
      <div class="cx-key-actions">${choices.map(([action, label], at) => `<button type="button" class="${at ? 'btn-line' : 'btn-main'} btn-sm" data-ext-action="${action}" data-cx-id="${esc(item.id)}">${esc(label)}</button>`).join('')}
      <button type="button" class="btn-line btn-sm" data-ext-ask-cancel>Close</button></div></div>`;
  function questions(item, esc) {
    const remove = (item.offers || []).some(offer => offer.action === 'remove');
    return (steps(item).some(step => step.kind === 'disconnect-choose')
        ? question(item, esc, 'disconnect', `Disconnect ${item.name}? Your agents can’t use it until you set it up again.`, [['disconnect', 'Disconnect']]) : '')
      + (remove ? question(item, esc, 'remove', REMOVE_AFTER, [['remove', 'Remove'], ['remove-delete', 'Remove and delete its data']]) : '');
  }
  // The set-up step: 'sign-in' (with `setup.sign_in`) leaves for the service, 'key' opens the fields form, 'cancel' ends a
  // set-up that was started, 'disconnect-choose' asks before 'disconnect' forgets the key. A `sign-in` extension without a key form only ends what is there.
  function steps(item) {
    if (kind(item) === 'pairing') return pairingSteps(item);
    if (usable(item) && kind(item) === 'sign-in' && item.setup.sign_in !== true) {
      if (['ready', 'needs_attention'].includes(item.status)) return [{kind: 'disconnect-choose', label: 'Disconnect', quiet: true}];
      return item.status === 'setting_up' ? [{kind: 'cancel', label: 'Cancel', quiet: true}] : [];
    }
    if (!usable(item) || kind(item) !== 'key') return [];
    if (item.status === 'ready') return [{kind: 'disconnect-choose', label: 'Disconnect', quiet: true}];
    const open = item.setup.sign_in === true
      ? [{kind: 'sign-in', label: 'Sign in'}, {kind: 'key', label: 'Paste a key', quiet: true}]
      : [{kind: 'key', label: item.status === 'needs_attention' ? 'Try again' : 'Set up'}];
    return item.status === 'setting_up' ? [...open, {kind: 'cancel', label: 'Cancel', quiet: true}] : open;
  }
  // {text, tone}: the status note, or for sign-in and pairing the first paragraph of the set-up guide, or for sign-in the
  // sentence that the step is not here yet. A pairing card never shows that sentence: with no note and no guide it shows nothing.
  function note(item) {
    if (item.note) return {text: item.note, tone: ['needs_attention', 'setting_up'].includes(item.status) ? 'warn' : 'info'};
    if (usable(item) && ['sign-in', 'pairing'].includes(kind(item)) && item.status !== 'ready') {
      if (item.setup.guide_intro) return {text: item.setup.guide_intro, tone: 'info'};
      if (kind(item) === 'sign-in') return {text: NOT_YET, tone: 'info'};
    }
    return null;
  }
  // One switch per agent the extension may be on for, none while set-up cannot work (they would do nothing). `waiting`
  // says it takes effect once the extension is ready.
  function switches(item) {
    if (!usable(item)) return [];
    return (item.agents || []).map(agent => ({agentId: agent.agent_id, name: agent.name, on: !!agent.on,
      waiting: !!agent.on && !agent.in_effect}));
  }
  // The note is text: escaped first, then a word in backticks is shown as inline code, as elsewhere in the dashboard.
  const noteHtml = (text, esc) => esc(text).replace(/`([^`]+)`/g, '<code>$1</code>');

  // A pairing extension whose manifest lists `setup.fields` takes those values on the card before a code can be shown
  // (Telegram's bot token): the same form and the same request as a key's, while the card is not set up.
  // iMessage has no code and no phone to link: its set-up only checks what macOS allows, so its button says so.
  const startLabel = item => item.id === 'imessage' ? 'Turn on' : 'Link a phone';
  const fieldsAtStart = item => Array.isArray(item.setup?.fields) && item.setup.fields.length > 0;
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
    const rows = switches(item);
    if (!rows.length) return '';
    return `<div class="cx-ext-agents" data-ext-agents>${rows.map(row => `<label class="cx-ext-agent">
        <input type="checkbox" data-ext-switch data-cx-id="${esc(item.id)}" data-agent-id="${esc(row.agentId)}"${row.on ? ' checked' : ''}>
        <span>${esc(row.name)}</span>${row.waiting ? '<span class="cx-ext-wait">On once it is ready</span>' : ''}</label>`).join('')}</div>`;
  }
  // Pairing: the owner scans a code shown on the card. Qorqbot answers the code as a PNG (`GET /root/connections/<id>/image`,
  // none when there is no code right now) and the card reads the status again with the action `refresh` while it is
  // `setting_up`, so it turns `ready`, or back to `not_set_up` with its note, by itself.
  const PAIRING_EVERY = 5000;
  const WAITING_FOR_CODE = 'Waiting for the code…';
  // Link a phone, Cancel while a code is shown, Try again after it failed, Disconnect once linked. A pairing extension
  // that lists its values gives them first ("Set up" opens the same form a key uses); Link a phone still starts the
  // pairing for one whose values were given another way.
  function pairingSteps(item) {
    if (!usable(item)) return [];
    if (item.status === 'ready') return [{kind: 'disconnect-choose', label: 'Disconnect', quiet: true}];
    if (item.status === 'setting_up') return [{kind: 'cancel', label: 'Cancel', quiet: true}];
    if (item.status === 'not_set_up') {
      return fieldsAtStart(item)
        ? [{kind: 'key', label: 'Set up'}, {kind: 'start', label: startLabel(item), quiet: true}]
        : [{kind: 'start', label: startLabel(item)}];
    }
    return item.status === 'needs_attention' ? [{kind: 'start', label: 'Try again'}] : [];
  }
  // The word the card shows beside its status once the pairing is done; the status chip stays "Ready".
  const linked = item => kind(item) === 'pairing' && item.status === 'ready' && item.id !== 'imessage' ? 'Linked' : null;
  // Whether the card reads its code and status again now: a usable pairing card that is setting up.
  const pairingPolls = item => usable(item) && kind(item) === 'pairing' && item.status === 'setting_up';
  // The code while setting up (`image` is an object URL of the PNG, none while there is no code) or the word "Linked".
  // A pairing that links instead of showing a code (Telegram does) has the address in `setup.link`, in the answer to
  // `refresh` only: the owner opens it on the device that has the service and presses Start there. Only an http(s)
  // address is ever put in the link, and the address itself is shown as its label, never as text.
  const LINK_TITLE = 'Open in Telegram';
  const LINK_SAID = 'Open this link on the device that has Telegram and press Start.';
  const linkAddress = item => typeof item.setup?.link === 'string' && /^https?:\/\/[^/\s]/i.test(item.setup.link) ? item.setup.link : '';
  function pairing(item, esc, image) {
    if (kind(item) !== 'pairing') return '';
    const word = linked(item);
    if (word) return `<p class="cx-note" data-tone="info" data-ext-linked>${esc(word)}</p>`;
    if (!pairingPolls(item)) return '';
    const address = linkAddress(item);
    const target = address ? `<p class="cx-note" data-tone="info" data-ext-pair-said>${esc(LINK_SAID)}</p>
      <a class="cx-pair-link" data-ext-pair-link="${esc(item.id)}" href="${esc(address)}" target="_blank" rel="noopener noreferrer">${esc(LINK_TITLE)}</a>` : '';
    const code = typeof image === 'string' && image.startsWith('blob:')
      ? `<img class="cx-pair-code" data-ext-pair-image="${esc(item.id)}" src="${esc(image)}" alt="Code to scan with your phone" width="192" height="192">`
      : address ? '' : `<p class="cx-note" data-tone="info" data-ext-pair-wait>${esc(WAITING_FOR_CODE)}</p>`;
    return `<div class="cx-pair" data-ext-pair="${esc(item.id)}">${code}${target}</div>`;
  }
  // The card, drawn as a Settings row. `esc` is the dashboard's escaping function.
  function render(item, {esc, image = null}) {
    const shown = status(item), told = note(item), panel = panelStep(item);
    const look = step => step.quiet || step.kind === 'panel' ? 'btn-line btn-sm' : 'btn-main btn-sm';
    const buttons = [...steps(item), ...(panel ? [panel] : []), ...downloads(item)].map(step => `<button type="button" class="${look(step)}" data-ext-action="${esc(step.kind)}" data-cx-id="${esc(item.id)}"${step.version ? ` data-ext-version="${esc(step.version)}"` : ''}${step.kind === 'panel' ? ' aria-expanded="false"' : ''}>${esc(step.label)}</button>`).join('');
    const title = `<h3>${esc(item.name)}</h3><span class="cx-status" data-tone="${shown.tone}">${esc(shown.label)}</span>`;
    const result = item.result ? `<p class="cx-note" data-tone="${item.failed ? 'warn' : 'info'}" data-ext-result>${noteHtml(item.result, esc)}</p>` : '';
    const panelBox = panel ? `<div class="cx-ext-panel" data-ext-panel="${esc(item.id)}" hidden></div>` : '';
    const body = `${told ? `<p class="cx-note" data-tone="${told.tone}">${noteHtml(told.text, esc)}</p>` : ''}${result}${pairing(item, esc, image)}${form(item, esc)}${questions(item, esc)}${agentRows(item, esc)}${panelBox}`;
    const search = [item.name, item.summary, shown.label].join(' ').toLowerCase();
    return `<div class="cx-row" data-cx-card="${esc(item.id)}" data-cx-contract data-tone="${shown.tone}" data-search="${esc(search)}">
      <span class="cx-icon">${icon}</span>
      <div class="cx-row-main"><div class="cx-row-title">${title}</div><p class="cx-row-does">${esc(item.summary)}</p>${body}</div>
      <div class="cx-row-action">${buttons}</div></div>`;
  }
  // Signing in. The server keeps the secret half of the sign-in and answers the address to open (`open_url`); this page keeps
  // only the id of the extension, in this tab's session storage, so only the tab that started a sign-in finishes it.
  const SIGN_IN = 'qorqut-sign-in';
  const SIGN_IN_UNAVAILABLE = 'Signing in could not be started. Paste a key instead.';
  const SIGN_IN_FAILED = 'Signing in did not finish. Try again.';
  const flag = {
    get: () => { try { return sessionStorage.getItem(SIGN_IN); } catch (_) { return null; } },
    set: id => { try { id ? sessionStorage.setItem(SIGN_IN, id) : sessionStorage.removeItem(SIGN_IN); } catch (_) { /* Private mode. */ } },
  };
  let finished = null;
  // Opens the service in this tab; it sends the browser back to this dashboard when the owner approves.
  async function startSignIn(id) {
    const answer = coreData(await post(path(id), request.signIn()));
    const target = typeof answer?.open_url === 'string' ? answer.open_url : '';
    if (!/^https?:\/\/[^/]/i.test(target)) throw new Error(SIGN_IN_UNAVAILABLE);
    flag.set(id);
    window.location.assign(target);
  }
  // On every load: back from the service the address carries `?code=`. The address is cleaned before anything is sent, then
  // the code is handed over once. The result is kept for the Connections panel, which shows it on the card of the extension
  // (`takeSignInResult`), and announced with the event `extension-sign-in-finished`.
  async function finishSignInFromAddress() {
    const id = flag.get();
    if (!id) return null;
    const address = new URL(window.location.href), code = address.searchParams.get('code');
    if (!code) return null;
    flag.set(null);
    address.searchParams.delete('code'); address.searchParams.delete('state');
    window.history.replaceState(window.history.state, '', address.pathname + address.search + address.hash);
    try { finished = {id, entry: coreData(await post(path(id), request.signInFinish(code)))}; }
    catch (failure) { finished = {id, failure: failure?.message || SIGN_IN_FAILED}; }
    document.dispatchEvent(new CustomEvent('extension-sign-in-finished', {detail: finished}));
    return finished;
  }
  // The result of the last sign-in that finished on this page, once; null when there is none.
  function takeSignInResult() { const result = finished; finished = null; return result; }
  return {UNREACHED, PAIRING_EVERY, status, steps, downloads, note, switches, path, request, linked, pairingPolls, render,
    startSignIn, finishSignInFromAddress, takeSignInResult, registerConnectionPanel, connectionPanel, panelStep};
})();
if (typeof window !== 'undefined') window.registerConnectionPanel = extensionCards.registerConnectionPanel;
if (typeof module !== 'undefined') module.exports = extensionCards;
if (typeof window !== 'undefined' && typeof post === 'function') void extensionCards.finishSignInFromAddress();
