// The lists are the client's own (GET <chat>/models -> {client, models, current}); the choice is stored by <chat>/options.
const chatModelPicker = (() => {
  const EFFORT_NAMES = {minimal: 'Minimal', low: 'Low', medium: 'Medium', high: 'High', xhigh: 'Extra high', max: 'Max', ultra: 'Ultra'};
  const effortName = value => EFFORT_NAMES[value] || value;
  const shortLabel = label => String(label || '').replace(/\s*\(recommended\)\s*$/i, '');
  const ENTITIES = {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'};
  const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, c => ENTITIES[c]);
  const modelsOf = catalog => Array.isArray(catalog?.models) ? catalog.models : [];
  const fullId = model => model.resolved || model.id;
  // An alias that only repeats another row's model (Claude Code's "Default") is left out.
  const rowsOf = models => models.filter(model => !(model.resolved && models.some(other => other !== model && !other.default
    && fullId(other) === model.resolved)));

  // What the client uses when nothing is chosen: `current.model`, else its default; a short alias beats a pinned version.
  function defaultRow(models, current) {
    const rows = rowsOf(models), listed = models.find(model => model.default);
    const standing = id => {
      const same = id ? rows.filter(model => fullId(model) === id) : []; return same.find(model => !model.older) || same[0];
    };
    return standing(current?.model) || standing(listed?.resolved) || listed || rows[0];
  }

  function pickerModel(options, catalog) {
    const models = modelsOf(catalog); if (!options || !models.length) return null;
    const current = catalog.current || {};
    const stored = options.model_fits !== false && typeof options.model === 'string' ? options.model : '';
    const chosen = !stored ? defaultRow(models, current)
      : models.find(model => model.id === stored) || {id: stored, label: stored, description: '', efforts: [], default_effort: null};
    const efforts = Array.isArray(chosen.efforts) ? chosen.efforts : [];
    const effort = [options.effort, current.efforts?.[fullId(chosen)],
      !stored || fullId(chosen) === current.model ? current.effort : null, chosen.default_effort]
      .find(value => value && efforts.includes(value)) || '';
    const rows = rowsOf(models);
    const listing = older => rows.filter(model => !!model.older === older).map(({id, label, description}) =>
      ({id, label, description: description || '', selected: id === chosen.id}));
    return {
      pill: [shortLabel(chosen.label), effort ? effortName(effort) : ''].filter(Boolean).join(' · '),
      main: listing(false),
      older: listing(true),
      efforts: efforts.map(value => ({value, label: effortName(value), selected: value === effort})),
    };
  }

  function changeFor(kind, value, options, catalog) {
    if (kind === 'effort') return {effort: value};
    const models = modelsOf(catalog), model = models.find(item => item.id === value);
    // Codex keeps its own default only while nothing is stored (its config can name another model).
    const unchosen = model && (catalog?.client === 'claude' ? model.default || model === defaultRow(models, catalog.current)
      : model.default && !options?.model);
    const body = {model: unchosen ? null : value};
    if (options?.effort && model && !(model.efforts || []).includes(options.effort)) body.effort = null;
    return body;
  }

  const CHEVRON = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>';

  // `base` is the agent's chat route, `label` the agent's name; read(path) and write(path, body) return response data.
  function mount({base, label, read, write, onError = () => {}, doc = globalThis.document}) {
    const el = doc.createElement('div'); el.className = 'gchat-model-wrap'; el.hidden = true;
    el.innerHTML = `<button type="button" class="gchat-model" aria-haspopup="true" aria-expanded="false"></button><div class="gchat-model-menu" role="dialog" aria-label="Model and effort for ${escapeHtml(label)}" hidden></div>`;
    const pill = el.firstElementChild, menu = el.lastElementChild;
    let options = null, catalog = null, showOlder = false, saving = false, note = '', disposed = false;
    const item = model => `<button type="button" class="gchat-model-item" data-model="${escapeHtml(model.id)}" aria-pressed="${model.selected}"><span>${escapeHtml(shortLabel(model.label))}</span>${model.description ? `<small>${escapeHtml(model.description)}</small>` : ''}</button>`;
    const effortButton = ({value, label, selected}) => `<button type="button" data-effort="${escapeHtml(value)}" aria-pressed="${selected}">${escapeHtml(label)}</button>`;
    const head = title => `<p class="gchat-model-head">${title}</p>`;

    function paint() {
      if (disposed) return;
      const view = pickerModel(options, catalog); el.hidden = !view;
      if (!view) { menu.hidden = true; return; }
      pill.innerHTML = `<span>${escapeHtml(view.pill)}</span>${CHEVRON}`; pill.title = `Model and effort for ${label}`;
      pill.disabled = saving; if (menu.hidden) return;
      const {main, older, efforts} = view;
      menu.innerHTML = `${head('Model')}${main.map(item).join('')}
        ${older.length ? `<button type="button" class="gchat-model-older" aria-expanded="${showOlder}">${showOlder ? 'Hide older versions' : `Older versions (${older.length})`}</button>${showOlder ? older.map(item).join('') : ''}` : ''}
        ${efforts.length ? `${head('Effort')}<div class="gchat-model-efforts">${efforts.map(effortButton).join('')}</div>` : ''}
        ${note ? `<p class="gchat-model-note" role="status">${escapeHtml(note)}</p>` : ''}`;
      for (const button of menu.querySelectorAll('button')) button.disabled = saving;
    }
    async function load() {
      try {
        [options, catalog] = await Promise.all([read(`${base}/options`), read(`${base}/models`)]);
      } catch { options = catalog = null; }
      paint();
    }
    async function choose(kind, value) {
      if (saving || !options) return;
      saving = true; note = ''; paint();
      try {
        options = await write(`${base}/options`, changeFor(kind, value, options, catalog));
        note = options?.applied ? 'Applies from the next message.' : `Applies the next time ${label} starts.`;
      } catch (error) {
        onError(error?.message || 'The model could not be changed. Try again.');
      } finally { saving = false; paint(); }
    }
    const expand = open => { menu.hidden = !open; pill.setAttribute('aria-expanded', String(open)); };
    pill.addEventListener('click', () => {
      if (!menu.hidden) return expand(false);
      note = ''; expand(true); paint(); if (!catalog?.models?.length) void load();
    });
    menu.addEventListener('click', event => {
      const button = event.target.closest('button'); if (!button || button.disabled) return;
      const {model, effort} = button.dataset;
      if (button.classList.contains('gchat-model-older')) {
        showOlder = !showOlder; paint();
      } else if (model !== undefined) void choose('model', model);
      else if (effort !== undefined) void choose('effort', effort);
    });
    const outside = event => { if (!menu.hidden && !el.contains(event.target)) expand(false); };
    const escape = event => { if (event.key !== 'Escape' || menu.hidden) return; expand(false); pill.focus(); };
    doc.addEventListener('pointerdown', outside); doc.addEventListener('keydown', escape); void load();
    return {el, reload: load, dispose() {
      disposed = true; doc.removeEventListener('pointerdown', outside); doc.removeEventListener('keydown', escape); el.remove();
    }};
  }

  return {pickerModel, changeFor, mount, effortName};
})();
if (typeof module !== 'undefined') module.exports = chatModelPicker;
