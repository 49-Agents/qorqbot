const appUpdate = (() => {
  const POLL_MS = 1000, STALLED_MS = 15 * 60 * 1000;
  const read = async () => coreData(await api('/root/app-update'));
  const act = async action => coreData(await post('/root/app-update', {action}));
  const RESTARTING = ['restarting', 'installing'];
  const needsPoll = view => !!view?.supported && ['downloading', 'verifying', ...RESTARTING].includes(view.phase);

  function controller({read: get = read, act: send = act, onChange = () => {}, reload = () => location.reload(),
    now = Date.now, schedule = setTimeout, cancel = clearTimeout, delay = POLL_MS} = {}) {
    const state = {view: null, loading: false, pending: null, error: '', updating: false, stalled: false, version: ''};
    let timer = null, seq = 0, stopped = false, changedAt = 0, signature = null, reloaded = false;
    const emit = () => { if (!stopped) onChange(state); };
    const unschedule = () => { cancel(timer); timer = null; };
    const settle = () => {
      unschedule();
      if (!stopped && !reloaded && !state.pending && (state.updating || needsPoll(state.view)))
        timer = schedule(() => refresh(), delay);
    };
    const begin = version => {
      if (!state.updating) { state.updating = true; state.stalled = false; changedAt = now(); signature = null; }
      if (version) state.version = version;
    };
    const end = () => { state.updating = state.stalled = false; };
    function update(next) {
      state.view = next;
      if (!next?.supported) return end();
      const restarting = RESTARTING.includes(next.phase);
      if (restarting) begin(next.install?.version || next.available?.version);
      if (!state.updating) return;
      const current = JSON.stringify(next);
      if (signature !== current) { signature = current; changedAt = now(); state.stalled = false; }
      if (restarting) return;
      if (!next.last) {
        if (next.phase === 'idle' || next.phase === 'ready') end();
      } else if (!next.last.ok) end();
      else if (!reloaded) { reloaded = true; reload(); }
    }
    const report = () => {
      if (state.updating && now() - changedAt >= STALLED_MS) state.stalled = true;
      emit(); settle();
    };
    async function refresh() {
      if (stopped) return state.view;
      const mine = ++seq, stale = () => stopped || mine !== seq;
      let failed = false;
      state.loading = !state.view; emit();
      try {
        const next = await get();
        if (stale()) return state.view;
        state.loading = false; update(next);
      } catch (_) {
        if (stale()) return state.view;
        state.loading = false; failed = true;
      }
      report();
      return failed ? null : state.view;
    }
    async function run(action) {
      if (stopped || state.pending || !state.view?.supported) return state.view;
      ++seq; unschedule();
      const restart = action === 'restart';
      state.pending = action; state.error = '';
      if (restart) begin(state.view.available?.version);
      emit();
      try {
        const next = await send(action);
        ++seq;
        if (!stopped) update(next);
      } catch (error) {
        // A lost answer to "restart" is expected while Qorqbot goes down; only a clear refusal ends the update.
        const refusal = error?.httpStatus >= 400 && error.httpStatus < 500 && typeof error.serverMessage === 'string'
          && !['network_unavailable', 'invalid_response', 'updating'].includes(error.code);
        if (!stopped && (!restart || refusal)) {
          state.error = error?.serverMessage || error?.message || 'That did not work. Try again.';
          if (restart) end();
        }
      } finally { state.pending = null; }
      emit(); settle();
      return state.view;
    }
    const stop = () => { stopped = true; ++seq; unschedule(); };
    return {state, refresh, run, stop};
  }

  const lastText = last => last.ok ? `Qorqbot was updated to ${last.version}.`
    : `The update to ${last.version} was not installed. ${last.message || ''}`.trim();
  // `at` is epoch seconds. "Up to date" is said only for a check that got an answer.
  function checkedText({at = null, failed = false} = {}) {
    const age = at ? ageText(at * 1000) : '';
    if (failed) return `Couldn’t check for updates.${age ? ` The last check was ${age}.` : ''}`;
    return age ? `Up to date, checked ${age}.` : 'Not checked for updates yet.';
  }
  const percentOf = value => Number.isFinite(value) ? Math.max(0, Math.min(100, Math.round(value))) : null;

  function rowState(view, {pending = null, error = ''} = {}) {
    if (!view?.supported) return null;
    const {phase, available} = view, version = available?.version || '';
    const row = {text: '', action: null, label: '', notes: '', progress: null, error, phase, pending};
    const set = (text, action = null, label = '') => Object.assign(row, {text, action, label});
    if (view.last) set(lastText(view.last), 'dismiss', 'OK');
    else if (phase === 'downloading') {
      set(`Downloading Qorqbot ${version}…`, 'cancel', 'Cancel');
      row.progress = percentOf(view.progress);
    } else if (phase === 'verifying') set('Checking the download…');
    else if (phase === 'ready') set(`Qorqbot ${version} is ready to install. Qorqbot restarts and is away for a few minutes. Agents stop and start again when you next message them.`, 'restart', 'Restart and update');
    else if (phase === 'failed') set(view.message || '', 'download', 'Try again');
    else if (phase !== 'idle') set('Updating Qorqbot…');
    else if (available) {
      set(`Qorqbot ${version} is available.`, 'download', 'Download update');
      row.notes = available.notes_url || '';
    } else set(checkedText(view.checked), 'check', pending === 'check' ? 'Checking…' : 'Check now');
    return row;
  }
  function rowHtml(row) {
    if (!row) return '';
    const {progress, action} = row, unknown = progress === null;
    const url = row.notes && typeof safeLinkUrl === 'function' ? safeLinkUrl(row.notes) : '';
    const notes = url ? ` <a href="${esc(url)}" target="_blank" rel="noopener noreferrer">What's new</a>` : '';
    const bar = !['downloading', 'verifying'].includes(row.phase) ? ''
      : `<div class="ac-progress${unknown ? ' is-indeterminate' : ''}" role="progressbar" aria-label="Qorqbot download" aria-valuemin="0" aria-valuemax="100"${unknown ? '' : ` aria-valuenow="${progress}"`}><i${unknown ? '' : ` style="width:${progress}%"`}></i></div>${unknown ? '' : `<p class="ac-percent">${progress}%</p>`}`;
    const kind = ['download', 'restart'].includes(action) ? 'btn-main' : 'btn-line';
    const button = action ? `<button type="button" class="${kind} btn-sm" data-update-action="${esc(action)}"${row.pending ? ' disabled' : ''}>${esc(row.label)}</button>` : '';
    const problem = row.error ? `<p class="ac-error" role="alert">${esc(row.error)}</p>` : '';
    return `<div class="st-row" data-search="update version download release check now up to date"><div class="st-row-text"><div class="st-label">Update</div><div class="st-help">${esc(row.text)}${notes}</div>${bar}${problem}</div><div class="st-control">${button}</div></div>`;
  }

  const STEPS = Object.entries({
    stop: 'Closing agent sessions', unpack: 'Unpacking the new version', check: 'Checking the package',
    switch: 'Switching to the new version', setup: 'Setting up', backup: 'Backing up your data',
    database: 'Updating the database', instructions: 'Updating agent instructions', agents: 'Updating agents',
    verify: 'Checking that everything opens', start: 'Starting Qorqbot',
  });
  // state -> [mark, spoken word]
  const MARKS = {pending: ['○', 'Pending'], running: ['◌', 'In progress'], done: ['✓', 'Done'],
    failed: ['×', 'Failed'], skipped: ['–', 'Skipped']};
  function steps(view) {
    const listed = view?.phase === 'installing' && view.install?.steps;
    const states = new Map((Array.isArray(listed) ? listed : []).map(step => [step.id, step.state]));
    return STEPS.map(([id, label]) => ({id, label, state: Object.hasOwn(MARKS, states.get(id)) ? states.get(id) : 'pending'}));
  }
  function cardHtml(state) {
    const list = steps(state.view).map(({id, label, state: at}) => `<li data-update-step="${id}" data-state="${at}"><span class="app-update-mark" aria-hidden="true">${MARKS[at][0]}</span><span>${esc(label)}</span><span class="ac-sr">${MARKS[at][1]}</span></li>`).join('');
    return `<h2 id="app-update-title">Updating Qorqbot${state.version ? ` to ${esc(state.version)}` : ''}</h2>
      <p>Keep this page open. Qorqbot comes back by itself.</p>
      ${state.view?.phase === 'installing' ? '' : '<p class="app-update-restarting" role="status">Restarting…</p>'}
      <ol class="app-update-steps">${list}</ol>
      ${state.stalled ? '<p class="app-update-delay" role="status">This is taking longer than expected. Look at the Qorqbot window, or start Qorqbot again.</p>' : ''}`;
  }
  const keepFocus = element => element.focus({preventScroll: true});
  let card = null, blocked = [], previousFocus = null;
  function paintCard(state) {
    if (!state.updating) {
      if (!card) return;
      card.remove(); card = null;
      blocked.forEach(element => { element.inert = false; }); blocked = [];
      if (previousFocus?.isConnected) keepFocus(previousFocus);
      previousFocus = null;
      return;
    }
    const created = !card;
    if (created) {
      previousFocus = document.activeElement;
      card = document.createElement('div'); card.className = 'app-update-gate';
      card.innerHTML = '<section class="onboarding-card app-update-card" role="dialog" aria-modal="true" aria-labelledby="app-update-title" tabindex="-1"></section>';
      document.body.append(card);
      blocked = [...document.body.children].filter(element => element !== card && !element.inert);
      blocked.forEach(element => { element.inert = true; });
    }
    const section = card.querySelector('section');
    section.innerHTML = cardHtml(state);
    if (created) keepFocus(section);
  }

  let shared = null, rowHost = null, painted = () => {}, hadFocus = false;
  function paintRow(state) {
    if (!rowHost?.isConnected) { rowHost = null; return; }
    // The row is redrawn on every change; keyboard focus must return to its button, also after a disabled wait.
    hadFocus = !!rowHost.contains?.(document.activeElement) || (hadFocus && document.activeElement === document.body);
    rowHost.innerHTML = rowHtml(rowState(state.view, state));
    const button = hadFocus && rowHost.querySelector('[data-update-action]:not(:disabled)');
    if (button) { keepFocus(button); hadFocus = false; }
    painted();
  }
  const main = () => shared ||= controller({onChange: state => { paintRow(state); paintCard(state); }});
  const view = () => main().state.view;
  const refresh = () => main().refresh();
  let started = null;
  const start = () => started ||= (async () => {
    const first = await refresh();
    if (first?.supported && first.last)
      notify({update: true, text: lastText(first.last), sub: 'Update', actions: [{label: 'OK', run: () => main().run('dismiss')}]});
    return first;
  })();
  function mount(host, {onPaint = () => {}} = {}) {
    rowHost = host; painted = onPaint;
    host.addEventListener('click', event => {
      const button = event.target.closest('[data-update-action]');
      if (button && !button.disabled) void main().run(button.dataset.updateAction);
    });
    paintRow(main().state);
  }

  return {read, act, needsPoll, controller, rowState, rowHtml, steps, cardHtml, view, refresh, start, mount};
})();
if (typeof module !== 'undefined') module.exports = appUpdate;
