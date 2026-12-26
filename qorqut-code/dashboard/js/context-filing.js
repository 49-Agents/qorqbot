// Which client and model file into shared Context: one row in Settings > Agents, right under the agents' rows.
// Server (qorqut/shared_context/filing_settings.py), owner only:
//   GET  /root/context-filing -> {client, model, effective_client, effective_model, model_default, model_fits, coordinator_client,
//                                 automatic_client, clients: {claude: {ready}, codex: {ready}}, defaults, suggestions, fixed}
//   POST the same path with any of {client, model} (null clears) -> the same view.
// Automatic (no client) files with the client Ordubashy uses. An empty model is the client's filing default. A change applies from
// the next filing, a retry of a blocked one included. `body`, `refusal`, `rowModel` and `controller` are DOM-free (tested with
// node --test); `mount` draws the row.
const contextFiling = (() => {
  const ROUTE = '/root/context-filing';
  const CLIENTS = ['claude', 'codex'];
  const NAMES = {claude: 'Claude Code', codex: 'Codex'};
  const DEFAULTS = {claude: 'claude-sonnet-5-6', codex: 'gpt-6.1-terra'};
  const MODEL_MAX = 100;
  const MODEL_OK = /^[A-Za-z0-9._:/\[\]][A-Za-z0-9._:/\[\]-]*$/;
  const LABEL = 'Context filing';
  const HELP = 'Files what you paste, upload and journal into shared Context. Automatic uses the client Ordubashy uses.';
  const defaultRead = async () => coreData(await api(ROUTE));
  const defaultWrite = async change => coreData(await post(ROUTE, change));

  const text = value => typeof value === 'string' ? value.trim() : '';
  const client = value => CLIENTS.includes(value) ? value : '';
  // The server's view in the shape the row shows. Empty means Automatic / default.
  function normalize(raw) {
    raw = raw && typeof raw === 'object' ? raw : {};
    const ready = name => !!(raw.clients && raw.clients[name] && raw.clients[name].ready);
    const list = name => Array.isArray(raw.suggestions?.[name]) ? raw.suggestions[name].filter(item => typeof item === 'string') : [DEFAULTS[name]];
    const fixed = raw.fixed && typeof raw.fixed === 'object' && client(raw.fixed.client) ? {client: raw.fixed.client, model: text(raw.fixed.model)} : null;
    return {client: client(raw.client), model: text(raw.model), effective: client(raw.effective_client) || 'claude',
      effectiveModel: text(raw.effective_model), automatic: client(raw.automatic_client) || client(raw.effective_client),
      coordinator: client(raw.coordinator_client), fits: raw.model_fits !== false,
      ready: {claude: ready('claude'), codex: ready('codex')},
      defaults: CLIENTS.reduce((all, name) => ({...all, [name]: text(raw.defaults?.[name]) || DEFAULTS[name]}), {}),
      suggestions: {claude: list('claude'), codex: list('codex')}, fixed};
  }
  // The request for one changed field; an empty value clears it. Returns {error} for a value the server would refuse.
  function body(field, value) {
    const v = text(value);
    if (field === 'client') return CLIENTS.includes(v) || !v ? {body: {client: v || null}} : {error: 'Choose Automatic, Claude Code or Codex.'};
    if (field === 'model') {
      if (v.length > MODEL_MAX) return {error: `A model name has at most ${MODEL_MAX} characters.`};
      if (v && !MODEL_OK.test(v)) return {error: 'A model name uses letters, digits and . _ : / [ ] - only.'};
      return {body: {model: v || null}};
    }
    return {error: 'Unknown setting.'};
  }
  // What the owner reads when a change does not go through.
  function refusal(error, field = '') {
    if (error && (error.httpStatus === 404 || error.httpStatus === 405)) return 'Choosing the Context filing client isn’t available in this version yet.';
    const message = error && typeof error.message === 'string' ? error.message.trim() : '';
    return message || `The ${field || 'setting'} could not be saved. Try again.`;
  }
  // The row: the client choices ({value, label, ready}), the shown values, the model placeholder and the line under it.
  function rowModel(view) {
    const v = normalize(view);
    const automatic = v.automatic ? `Automatic (${NAMES[v.automatic]})` : 'Automatic';
    const choices = [{value: '', label: automatic}].concat(CLIENTS.map(name =>
      ({value: name, label: v.ready[name] ? NAMES[name] : `${NAMES[name]} (not connected)`, ready: v.ready[name]})));
    const using = v.effective;
    // A stored model of the other client's family is not used: shown as the default, with the reason.
    const stale = !v.fits && !!v.model;
    const model = v.effectiveModel || v.defaults[using];
    let notice = `Files with ${NAMES[using]}, ${model}.`;
    if (!v.ready[using]) notice = `${NAMES[using]} isn’t connected yet, so nothing can be filed into Context. Connect it under Claude Code and Codex above${v.ready[using === 'claude' ? 'codex' : 'claude'] ? `, or choose ${NAMES[using === 'claude' ? 'codex' : 'claude']}` : ''}.`;
    if (stale) notice = `“${v.model}” is not a ${NAMES[using]} model, so ${NAMES[using]} files with ${v.defaults[using]}. Choose a model for it below.`;
    if (v.fixed) notice = `This service was started with its own Context configuration (${NAMES[v.fixed.client]}, ${v.fixed.model}), which decides until Qorqbot starts without it. Your choice here is kept for then.`;
    return {client: v.client, model: stale ? '' : v.model, placeholder: v.defaults[using], choices,
      suggestions: v.suggestions[using] || [], notice, fixed: !!v.fixed};
  }
  const isMissing = error => !!error && (error.httpStatus === 404 || error.httpStatus === 405);

  // Holds the one row and sends changes. No DOM: `onChange(state)` repaints.
  function controller({read = defaultRead, write = defaultWrite, onChange = () => {}} = {}) {
    const state = {loading: true, missing: false, view: null, error: '', saved: false, saving: false};
    const emit = () => onChange(state);
    async function load() {
      emit();
      try { state.view = await read(); state.error = ''; }
      catch (error) { if (isMissing(error)) state.missing = true; else state.error = refusal(error); }
      state.loading = false;
      emit();
    }
    // One field. Resolves true when it was saved.
    async function change(field, value) {
      if (state.saving) return false;
      const request = body(field, value);
      state.saved = false;
      // Leaving a field as it was sends nothing.
      if (!request.error && state.view && (normalize(state.view)[field] || null) === Object.values(request.body)[0]) return true;
      if (request.error) { state.error = request.error; emit(); return false; }
      state.saving = true; state.error = ''; emit();
      try { state.view = await write(request.body); state.saved = true; return true; }
      catch (error) { state.error = refusal(error, field); return false; }
      finally { state.saving = false; emit(); }
    }
    return {state, load, change};
  }

  const optionHtml = (value, label, selected) => `<option value="${esc(value)}"${selected ? ' selected' : ''}>${esc(label)}</option>`;
  function rowHtml(state) {
    const name = `<div class="ao-name">${esc(LABEL)}</div>`;
    if (state.missing) return `<div class="ao-main">${name}<p class="ao-note">${esc(refusal({httpStatus: 404}))}</p></div>`;
    if (!state.view) return `<div class="ao-main">${name}<p class="ao-note ${state.error ? 'is-error' : ''}" ${state.error ? 'role="alert"' : ''}>${esc(state.error || 'Reading…')}</p></div>`;
    const m = rowModel(state.view), disabled = state.saving ? 'disabled' : '';
    const note = state.error || (state.saved ? 'Saved. Applies from the next filing, including a retry.' : m.notice);
    return `<div class="ao-main">${name}<p class="ao-note cf-help">${esc(HELP)}</p>
      <p class="ao-note${state.error ? ' is-error' : ''}" data-cf-note ${state.error ? 'role="alert"' : 'role="status"'}>${esc(note)}</p></div>
      <div class="ao-fields">
        <label class="ef-label ao-field">Client<select class="ef-control" data-cf-field="client" ${disabled}>${m.choices.map(c => optionHtml(c.value, c.label, c.value === m.client)).join('')}</select></label>
        <label class="ef-label ao-field cf-model">Model<input type="text" class="ef-control" data-cf-field="model" list="cf-models" value="${esc(m.model)}" placeholder="${esc(m.placeholder)}" maxlength="${MODEL_MAX}" autocomplete="off" spellcheck="false" ${disabled}>
          <datalist id="cf-models">${m.suggestions.map(item => `<option value="${esc(item)}"></option>`).join('')}</datalist></label>
      </div>`;
  }

  // Draws the row into `container`. Returns {root, load, state}; `load()` reads the setting again.
  function mount(container, options = {}) {
    const root = document.createElement('div');
    root.className = 'ao-row cf-row';
    root.dataset.search = `${LABEL} ${HELP} client model claude codex automatic filing context`.toLowerCase();
    container.replaceChildren(root);
    const ctl = controller({read: options.read, write: options.write, onChange: paint});
    let seen = '';
    function paint(state) {
      if (!root.isConnected) return;
      // Redrawn only when what it shows changes, so a field being typed in keeps its focus.
      const signature = JSON.stringify([state.view, state.error, state.saved, state.saving, state.missing]);
      if (signature === seen) return;
      seen = signature;
      const field = root.contains(document.activeElement) ? document.activeElement.dataset.cfField : '';
      root.innerHTML = rowHtml(state);
      if (field) root.querySelector(`[data-cf-field="${field}"]:not(:disabled)`)?.focus({preventScroll: true});
      root.dispatchEvent(new CustomEvent('context-filing-painted', {bubbles: true}));
    }
    root.addEventListener('change', event => {
      const field = event.target.closest('[data-cf-field]');
      if (field) void ctl.change(field.dataset.cfField, field.value);
    });
    void ctl.load();
    return {root, load: ctl.load, state: ctl.state};
  }

  return {normalize, body, refusal, rowModel, controller, mount, CLIENTS, NAMES, DEFAULTS, ROUTE, LABEL, HELP};
})();
if (typeof module !== 'undefined') module.exports = contextFiling;
