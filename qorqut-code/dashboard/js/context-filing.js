// Server: GET/POST /root/context-filing (null clears a field); no client means Automatic, no model the filing default.
const contextFiling = (() => {
  const ROUTE = '/root/context-filing'; const CLIENTS = ['claude', 'codex'];
  const NAMES = {claude: 'Claude Code', codex: 'Codex'}; const DEFAULTS = {claude: 'claude-sonnet-5-6', codex: 'gpt-6.1-terra'};
  const LABEL = 'Context filing';
  const HELP = 'Files what you paste, upload and journal into shared Context. Automatic uses the client Ordubashy uses.';
  const text = value => typeof value === 'string' ? value.trim() : ''; const client = value => CLIENTS.includes(value) ? value : '';
  const perClient = pick => Object.fromEntries(CLIENTS.map(name => [name, pick(name)]));
  const isMissing = error => error?.httpStatus === 404 || error?.httpStatus === 405;

  function normalize(raw) {
    raw = raw && typeof raw === 'object' ? raw : {};
    const fixed = client(raw.fixed?.client) ? {client: raw.fixed.client, model: text(raw.fixed.model)} : null;
    return {client: client(raw.client), model: text(raw.model), effective: client(raw.effective_client) || 'claude',
      effectiveModel: text(raw.effective_model), automatic: client(raw.automatic_client) || client(raw.effective_client),
      coordinator: client(raw.coordinator_client), fits: raw.model_fits !== false,
      ready: perClient(name => !!raw.clients?.[name]?.ready),
      defaults: perClient(name => text(raw.defaults?.[name]) || DEFAULTS[name]),
      suggestions: perClient(name => Array.isArray(raw.suggestions?.[name])
        ? raw.suggestions[name].filter(item => typeof item === 'string') : [DEFAULTS[name]]),
      fixed};
  }
  function body(field, value) {
    const v = text(value), request = {body: {[field]: v || null}};
    if (field === 'client') return !v || CLIENTS.includes(v) ? request : {error: 'Choose Automatic, Claude Code or Codex.'};
    if (field !== 'model') return {error: 'Unknown setting.'};
    if (v.length > 100) return {error: 'A model name has at most 100 characters.'};
    if (v && !/^[A-Za-z0-9._:/\[\]][A-Za-z0-9._:/\[\]-]*$/.test(v)) return {error: 'A model name uses letters, digits and . _ : / [ ] - only.'};
    return request;
  }
  function refusal(error, field = '') {
    if (isMissing(error)) return 'Choosing the Context filing client isn’t available in this version yet.';
    return text(error?.message) || `The ${field || 'setting'} could not be saved. Try again.`;
  }
  function rowModel(view) {
    const v = normalize(view), using = v.effective, other = using === 'claude' ? 'codex' : 'claude', name = NAMES[using];
    const choices = [{value: '', label: v.automatic ? `Automatic (${NAMES[v.automatic]})` : 'Automatic'},
      ...CLIENTS.map(c => ({value: c, label: v.ready[c] ? NAMES[c] : `${NAMES[c]} (not connected)`, ready: v.ready[c]}))];
    const stale = !v.fits && !!v.model;
    const notice = v.fixed
      ? `This service was started with its own Context configuration (${NAMES[v.fixed.client]}, ${v.fixed.model}), which decides until Qorqbot starts without it. Your choice here is kept for then.`
      : stale ? `“${v.model}” is not a ${name} model, so ${name} files with ${v.defaults[using]}. Choose a model for it below.`
        : !v.ready[using] ? `${name} isn’t connected yet, so nothing can be filed into Context. Connect it under Claude Code and Codex above${v.ready[other] ? `, or choose ${NAMES[other]}` : ''}.`
          : `Files with ${name}, ${v.effectiveModel || v.defaults[using]}.`;
    return {client: v.client, model: stale ? '' : v.model, placeholder: v.defaults[using], choices,
      suggestions: v.suggestions[using] || [], notice, fixed: !!v.fixed};
  }

  function controller({read = async () => coreData(await api(ROUTE)), write = async change => coreData(await post(ROUTE, change)),
    onChange = () => {}} = {}) {
    const state = {loading: true, missing: false, view: null, error: '', saved: false, saving: false};
    const emit = () => onChange(state);
    async function load() {
      emit();
      try {
        state.view = await read(); state.error = '';
      } catch (error) {
        if (isMissing(error)) state.missing = true;
        else state.error = refusal(error);
      }
      state.loading = false; emit();
    }
    async function change(field, value) {
      if (state.saving) return false;
      const request = body(field, value); state.saved = false;
      if (request.error) { state.error = request.error; emit(); return false; }
      if (state.view && (normalize(state.view)[field] || null) === request.body[field]) return true;
      state.saving = true;
      state.error = ''; emit();
      try {
        state.view = await write(request.body); state.saved = true; return true;
      } catch (error) {
        state.error = refusal(error, field); return false;
      } finally { state.saving = false; emit(); }
    }
    return {state, load, change};
  }

  const option = (value, label, selected) => `<option value="${esc(value)}"${selected ? ' selected' : ''}>${esc(label)}</option>`;
  function rowHtml(state) {
    const name = `<div class="ao-main"><div class="ao-name">${esc(LABEL)}</div>`; const alert = state.error ? 'role="alert"' : '';
    if (state.missing) return `${name}<p class="ao-note">${esc(refusal({httpStatus: 404}))}</p></div>`;
    if (!state.view) return `${name}<p class="ao-note ${state.error ? 'is-error' : ''}" ${alert}>${esc(state.error || 'Reading…')}</p></div>`;
    const view = rowModel(state.view), off = state.saving ? 'disabled' : '';
    const note = state.error || (state.saved ? 'Saved. Applies from the next filing, including a retry.' : view.notice);
    return `${name}<p class="ao-note cf-help">${esc(HELP)}</p>
      <p class="ao-note${state.error ? ' is-error' : ''}" data-cf-note ${alert || 'role="status"'}>${esc(note)}</p></div>
      <div class="ao-fields">
        <label class="ef-label ao-field">Client<select class="ef-control" data-cf-field="client" ${off}>${view.choices.map(c => option(c.value, c.label, c.value === view.client)).join('')}</select></label>
        <label class="ef-label ao-field cf-model">Model<input type="text" class="ef-control" data-cf-field="model" list="cf-models" value="${esc(view.model)}" placeholder="${esc(view.placeholder)}" maxlength="100" autocomplete="off" spellcheck="false" ${off}>
          <datalist id="cf-models">${view.suggestions.map(item => `<option value="${esc(item)}"></option>`).join('')}</datalist></label>
      </div>`;
  }

  function mount(container, options = {}) {
    const root = document.createElement('div'); root.className = 'ao-row cf-row';
    root.dataset.search = `${LABEL} ${HELP} client model claude codex automatic filing context`.toLowerCase();
    container.replaceChildren(root); const row = controller({read: options.read, write: options.write, onChange: paint});
    let seen = '';
    function paint(state) {
      if (!root.isConnected) return;
      const signature = JSON.stringify([state.view, state.error, state.saved, state.saving, state.missing]);
      if (signature === seen) return;
      seen = signature;
      const field = root.contains(document.activeElement) && document.activeElement.dataset.cfField;
      root.innerHTML = rowHtml(state);
      if (field) root.querySelector(`[data-cf-field="${field}"]:not(:disabled)`)?.focus({preventScroll: true});
      root.dispatchEvent(new CustomEvent('context-filing-painted', {bubbles: true}));
    }
    root.addEventListener('change', event => {
      const field = event.target.closest('[data-cf-field]'); if (field) void row.change(field.dataset.cfField, field.value);
    });
    void row.load(); return {root, load: row.load, state: row.state};
  }

  return {normalize, body, refusal, rowModel, controller, mount, CLIENTS, NAMES, DEFAULTS, ROUTE, LABEL, HELP};
})();
if (typeof module !== 'undefined') module.exports = contextFiling;
