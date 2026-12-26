// Server: GET/POST /root/agents/<id>/chat/options (null clears a field) answer {client, model, effort, effective_client,
// clients, session_open}; a client change with a session open needs use-other-product.
const agentOptions = (() => {
  const CLIENTS = ['claude', 'codex']; const NAMES = {claude: 'Claude Code', codex: 'Codex'};
  const EFFORTS = ['minimal', 'low', 'medium', 'high', 'xhigh', 'max'];
  const SUGGESTIONS = {claude: ['opus', 'sonnet', 'haiku'], codex: ['gpt-6-luna']};
  const NOTE = 'A model or effort you choose applies from the agent’s next message; an emptied field applies the next time its session starts. A change of client restarts an agent that is running, and clears a model that belongs to the other client.';
  const base = id => `/root/agents/${encodeURIComponent(id)}/chat/options`;
  const text = value => typeof value === 'string' ? value.trim() : '';
  const oneOf = (values, value) => values.includes(value) ? value : '';
  const perClient = pick => Object.fromEntries(CLIENTS.map(name => [name, pick(name)]));

  function normalize(raw) {
    raw = raw && typeof raw === 'object' ? raw : {};
    return {client: oneOf(CLIENTS, raw.client), model: text(raw.model), effort: oneOf(EFFORTS, raw.effort),
      effective: oneOf(CLIENTS, raw.effective_client), ready: perClient(name => !!raw.clients?.[name]?.ready),
      open: raw.session_open === true, fits: raw.model_fits !== false,
      suggestions: perClient(name => Array.isArray(raw.suggestions?.[name])
        ? raw.suggestions[name].filter(item => typeof item === 'string') : SUGGESTIONS[name])};
  }
  function body(field, value) {
    const v = text(value), request = {body: {[field]: v || null}};
    if (field === 'client') return !v || CLIENTS.includes(v) ? request : {error: 'Choose Claude Code or Codex.'};
    if (field === 'effort') return !v || EFFORTS.includes(v) ? request : {error: 'Choose one of the listed efforts.'};
    if (field !== 'model') return {error: 'Unknown setting.'};
    if (v.length > 100) return {error: 'A model name has at most 100 characters.'};
    if (v && !/^[A-Za-z0-9._:/\[\]][A-Za-z0-9._:/\[\]-]*$/.test(v)) return {error: 'A model name uses letters, digits and . _ : / [ ] - only.'};
    return request;
  }
  function refusal(error, field = '') {
    if (String(error?.code || '') === 'session_open') return 'This agent’s session is open. End the session in its Chat first, then choose Automatic.';
    if (error?.httpStatus === 404) return 'This setting isn’t available for this agent.';
    return text(error?.message) || `The ${field || 'setting'} could not be saved. Try again.`;
  }
  const restartQuestion = (name, client) => ({
    text: `${name} is running. Restart it on ${NAMES[client]}? What it is doing now is interrupted, and it continues after the restart.`,
    confirm: `Restart on ${NAMES[client]}`, cancel: 'Leave as it is'});
  const notConnected = client => `${NAMES[client]} isn’t connected yet. Connect it under Claude Code and Codex above`;

  function rowModel(view) {
    const v = normalize(view), using = v.client || v.effective;
    const choices = [{value: '', label: v.effective ? `Automatic (${NAMES[v.effective]})` : 'Automatic'},
      ...CLIENTS.map(name => ({value: name, label: v.ready[name] ? NAMES[name] : `${NAMES[name]} (not connected)`, ready: v.ready[name]}))];
    // The server ignores a stored model of the other client's family: shown as the default, with the reason.
    const stale = !v.fits && !!v.model;
    const notice = stale
      ? `“${v.model}” is not a ${NAMES[using] || 'model of this client'} model, so ${NAMES[using] || 'the client'} starts on its default. Choose a model for it below.`
      : using && !v.ready[using] ? `${notConnected(using)}.` : '';
    return {client: v.client, model: stale ? '' : v.model, effort: v.effort, choices, suggestions: v.suggestions[using] || [],
      notice, open: v.open};
  }

  // agents: [{agent_id, name}]. A row's `move` is the client its open restart question is about.
  function controller({agents, read = async id => coreData(await api(base(id))),
    write = async (id, change) => coreData(await post(base(id), change)),
    restart = async (id, client) => coreData(await post(`/root/agents/${encodeURIComponent(id)}/chat/use-other-product`, {client})),
    onChange = () => {}} = {}) {
    const state = {loading: true, unavailable: false, rows: agents.map(agent =>
      ({id: agent.agent_id, name: agent.name, view: null, error: '', saved: '', saving: false, missing: false, move: ''}))};
    const emit = () => onChange(state); const rowOf = id => state.rows.find(row => row.id === id);
    async function load() {
      emit();
      await Promise.all(state.rows.map(async row => {
        try {
          row.view = await read(row.id); row.error = '';
        } catch (error) {
          if (error?.httpStatus === 404 || error?.httpStatus === 405) row.missing = true;
          else row.error = refusal(error);
        }
      }));
      state.loading = false;
      state.unavailable = state.rows.length > 0 && state.rows.every(row => row.missing); // no such routes on this server
      emit();
    }
    function ask(row, client, view) {
      row.error = view && !view.ready[client] ? `${notConnected(client)}, then choose it again.` : '';
      if (!row.error) row.move = client;
      emit(); return false;
    }
    async function send(row, work, field, onError) {
      row.saving = true; row.error = ''; emit();
      try {
        await work(); return true;
      } catch (error) {
        if (onError?.(error)) return false;
        row.error = refusal(error, field); return false;
      } finally { row.saving = false; emit(); }
    }
    async function change(id, field, value) {
      const row = rowOf(id); if (!row || row.saving) return false;
      const request = body(field, value), client = field === 'client'; row.saved = '';
      if (client) row.move = '';
      const view = !request.error && row.view && normalize(row.view), wanted = request.body?.[field];
      const same = view && (view[field] || null) === wanted; row.error = request.error || '';
      emit(); if (request.error || same) return !!same;
      if (client && wanted && view?.open && wanted !== view.effective) return ask(row, wanted, view);
      return send(row, async () => {
        row.view = await write(id, request.body); row.saved = 'Saved.';
      }, field, error => { // the session was opened after this row was read
        if (!client || !wanted || error?.code !== 'session_open') return false;
        ask(row, wanted, view); return true;
      });
    }
    async function move(id) {
      const row = rowOf(id); if (!row || row.saving || !row.move) return false;
      const client = row.move;
      return send(row, async () => {
        const next = await restart(id, client); row.view = next;
        row.move = ''; row.saved = next?.restarted ? `Restarted on ${NAMES[client]}.` : 'Saved.';
      }, 'client');
    }
    function stay(id) {
      const row = rowOf(id); if (!row || row.saving) return;
      row.move = row.error = ''; emit();
    }
    return {state, load, change, move, stay};
  }

  const option = (value, label, selected) => `<option value="${esc(value)}"${selected ? ' selected' : ''}>${esc(label)}</option>`;
  function rowHtml(row, index) {
    const name = `<div class="ao-main"><div class="ao-name">${esc(row.name)}</div>`; const alert = row.error ? 'role="alert"' : '';
    if (row.missing) return `${name}<p class="ao-note">Not available for this agent.</p></div>`;
    if (!row.view) return `${name}<p class="ao-note ${row.error ? 'is-error' : ''}" ${alert}>${esc(row.error || 'Reading…')}</p></div>`;
    const view = rowModel(row.view), list = `ao-${index}-models`, off = row.saving ? 'disabled' : '';
    const asked = row.move && restartQuestion(row.name, row.move);
    const note = row.error || (!row.move ? [row.saved, view.notice].filter(Boolean).join(' ')
      : row.saving ? `Restarting on ${NAMES[row.move]}…` : '');
    const select = (field, label, options) => `<label class="ef-label ao-field">${label}<select class="ef-control" data-ao-field="${field}" ${off}>${options.join('')}</select></label>`;
    return `${name}
      <p class="ao-note${row.error ? ' is-error' : ''}" data-ao-note ${alert || 'role="status"'}>${esc(note)}</p>
      ${asked ? `<div class="ao-ask" role="group" aria-label="${esc(asked.confirm)}"><p>${esc(asked.text)}</p>
        <button type="button" class="btn-main btn-sm" data-ao-move ${off}>${esc(asked.confirm)}</button>
        <button type="button" class="btn-line btn-sm" data-ao-stay ${off}>${esc(asked.cancel)}</button></div>` : ''}</div>
      <div class="ao-fields">
        ${select('client', 'Client', view.choices.map(c => option(c.value, c.label, c.value === (row.move || view.client))))}
        <label class="ef-label ao-field">Model<input type="text" class="ef-control" data-ao-field="model" list="${list}" value="${esc(view.model)}" placeholder="default" maxlength="100" autocomplete="off" spellcheck="false" ${off}>
          <datalist id="${list}">${view.suggestions.map(item => `<option value="${esc(item)}"></option>`).join('')}</datalist></label>
        ${select('effort', 'Effort', [option('', 'Default', !view.effort), ...EFFORTS.map(e => option(e, e, e === view.effort))])}
      </div>`;
  }

  // options.foot false leaves the closing note out, for a caller that adds a row and the note after these.
  function mount(container, agents, options = {}) {
    const root = document.createElement('div'), foot = options.foot !== false;
    root.className = 'ao-list' + (foot ? '' : ' ao-open-end'); container.replaceChildren(root);
    const rows = controller({agents, read: options.read, write: options.write, restart: options.restart, onChange: paint});
    let seen = ''; const painted = () => root.dispatchEvent(new CustomEvent('agent-options-painted', {bubbles: true}));
    function paint(state) {
      if (!root.isConnected) return;
      if (state.unavailable) {
        root.innerHTML = '<p class="ao-empty">Choosing a client, model and effort for each agent isn’t available in this version yet.</p>';
        seen = ''; painted(); return;
      }
      if (!state.rows.length) { root.innerHTML = '<p class="ao-empty">No agents yet.</p>'; return; }
      const signature = JSON.stringify(state.rows.map(r => [r.id, r.view, r.error, r.saved, r.saving, r.missing, r.move]));
      if (signature === seen) return;
      seen = signature; const active = document.activeElement;
      const keep = active && root.contains(active) && active.closest('[data-ao-row]')?.dataset.aoRow;
      const field = keep && (active.dataset.aoField || 'client');
      root.innerHTML = state.rows.map((row, i) => `<div class="ao-row" data-ao-row="${esc(row.id)}" data-search="${esc(`${row.name} client model effort claude codex agent`.toLowerCase())}">${rowHtml(row, i)}</div>`).join('')
        + (foot ? `<p class="ao-foot">${esc(NOTE)}</p>` : '');
      if (keep) root.querySelector(`[data-ao-row="${CSS.escape(keep)}"] [data-ao-field="${field}"]:not(:disabled)`)?.focus({preventScroll: true});
      painted();
    }
    root.addEventListener('change', event => {
      const field = event.target.closest('[data-ao-field]'), row = event.target.closest('[data-ao-row]');
      if (field && row) void rows.change(row.dataset.aoRow, field.dataset.aoField, field.value);
    });
    root.addEventListener('click', event => {
      const row = event.target.closest('[data-ao-row]');
      if (event.target.closest('[data-ao-move]')) void rows.move(row.dataset.aoRow);
      else if (event.target.closest('[data-ao-stay]')) rows.stay(row.dataset.aoRow);
    });
    void rows.load(); return {root, load: rows.load, state: rows.state};
  }

  return {normalize, body, refusal, restartQuestion, rowModel, controller, mount, CLIENTS, NAMES, EFFORTS, SUGGESTIONS, NOTE};
})();
if (typeof module !== 'undefined') module.exports = agentOptions;
