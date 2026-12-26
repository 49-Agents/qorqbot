// The update view and actions use the same owner-only route.
const appUpdate = (() => {
  const POLL_MS = 1000, STALLED_MS = 15 * 60 * 1000;
  const read = async () => coreData(await api('/root/app-update'));
  const act = async action => coreData(await post('/root/app-update', {action}));
  const needsPoll = view => !!view?.supported && ['downloading', 'verifying', 'restarting', 'installing'].includes(view.phase);

  // Holds the update view without a DOM, and ignores answers older than a later request.
  function controller({read: get = read, act: send = act, onChange = () => {}, reload = () => location.reload(),
    now = Date.now, schedule = setTimeout, cancel = clearTimeout, delay = POLL_MS} = {}) {
    const state = {view: null, loading: false, pending: null, error: '', updating: false, stalled: false, version: ''};
    let timer = null, seq = 0, stopped = false, changedAt = 0, signature = null, reloaded = false;
    const emit = () => { if (!stopped) onChange(state); };
    const settle = () => {
      cancel(timer); timer = null;
      if (!stopped && !reloaded && !state.pending && (state.updating || needsPoll(state.view)))
        timer = schedule(() => refresh(), delay);
    };
    function begin(version) {
      if (!state.updating) { state.updating = true; state.stalled = false; changedAt = now(); signature = null; }
      if (version) state.version = version;
    }
    function update(next) {
      state.view = next;
      if (!next?.supported) { state.updating = false; state.stalled = false; return; }
      if (next.phase === 'restarting' || next.phase === 'installing')
        begin(next.install?.version || next.available?.version);
      if (!state.updating) return;
      const current = JSON.stringify(next);
      if (signature !== current) { signature = current; changedAt = now(); state.stalled = false; }
      if (!['restarting', 'installing'].includes(next.phase)) {
        if (next.last) {
          if (next.last.ok && !reloaded) { reloaded = true; reload(); }
          else if (!next.last.ok) { state.updating = false; state.stalled = false; }
        } else if (next.phase === 'idle' || next.phase === 'ready') {
          state.updating = false; state.stalled = false;
        }
      }
    }
    async function refresh() {
      if (stopped) return state.view;
      const mine = ++seq;
      state.loading = !state.view; emit();
      try {
        const next = await get();
        if (stopped || mine !== seq) return state.view;
        state.loading = false; update(next);
      } catch (_) {
        if (stopped || mine !== seq) return state.view;
        state.loading = false;
        if (state.updating && now() - changedAt >= STALLED_MS) state.stalled = true;
        emit(); settle();
        return null;
      }
      if (state.updating && now() - changedAt >= STALLED_MS) state.stalled = true;
      emit(); settle();
      return state.view;
    }
    async function run(action) {
      if (stopped || state.pending || !state.view?.supported) return state.view;
      ++seq; cancel(timer); timer = null;
      state.pending = action; state.error = '';
      if (action === 'restart') begin(state.view.available?.version);
      emit();
      try {
        const next = await send(action);
        ++seq;
        if (!stopped) update(next);
      } catch (error) {
        if (!stopped) {
          const refusal = error?.httpStatus >= 400 && error.httpStatus < 500 && typeof error.serverMessage === 'string'
            && !['network_unavailable', 'invalid_response', 'updating'].includes(error.code);
          if (action !== 'restart' || refusal) {
            state.error = error?.serverMessage || error?.message || 'That did not work. Try again.';
            if (action === 'restart') { state.updating = false; state.stalled = false; }
          }
        }
      } finally { state.pending = null; }
      emit(); settle();
      return state.view;
    }
    const stop = () => { stopped = true; ++seq; cancel(timer); timer = null; };
    return {state, refresh, run, stop};
  }

  const lastText = last => last.ok ? `Qorqbot was updated to ${last.version}.`
    : `The update to ${last.version} was not installed. ${last.message || ''}`.trim();
  // "Up to date" is said only for a check that got an answer. `checked` is {at: epoch seconds or null, failed}.
  function checkedText({at = null, failed = false} = {}) {
    const age = at ? ageText(at * 1000) : '';
    if (failed) return `Couldn’t check for updates.${age ? ` The last check was ${age}.` : ''}`;
    return age ? `Up to date, checked ${age}.` : 'Not checked for updates yet.';
  }

  function rowState(view, {pending = null, error = ''} = {}) {
    if (!view?.supported) return null;
    const version = view.available?.version || '', row = {text: '', action: null, label: '', notes: '', progress: null, error};
    if (view.last) {
      row.text = lastText(view.last);
      row.action = 'dismiss'; row.label = 'OK';
    } else if (view.phase === 'downloading') {
      row.text = `Downloading Qorqbot ${version}…`; row.action = 'cancel'; row.label = 'Cancel';
      row.progress = typeof view.progress === 'number' && Number.isFinite(view.progress)
        ? Math.max(0, Math.min(100, Math.round(view.progress))) : null;
    } else if (view.phase === 'verifying') {
      row.text = 'Checking the download…';
    } else if (view.phase === 'ready') {
      row.text = `Qorqbot ${version} is ready to install. Qorqbot restarts and is away for a few minutes. Agents stop and start again when you next message them.`;
      row.action = 'restart'; row.label = 'Restart and update';
    } else if (view.phase === 'failed') {
      row.text = view.message || ''; row.action = 'download'; row.label = 'Try again';
    } else if (view.available && view.phase === 'idle') {
      row.text = `Qorqbot ${version} is available.`; row.action = 'download'; row.label = 'Download update';
      row.notes = view.available.notes_url || '';
    } else if (view.phase === 'idle') {
      row.text = checkedText(view.checked); row.action = 'check'; row.label = pending === 'check' ? 'Checking…' : 'Check now';
    } else {
      row.text = 'Updating Qorqbot…';
    }
    row.phase = view.phase; row.pending = pending;
    return row;
  }
  function rowHtml(row) {
    if (!row) return '';
    const safeNotes = row.notes && typeof safeLinkUrl === 'function' ? safeLinkUrl(row.notes) : '';
    const notes = safeNotes ? ` <a href="${esc(safeNotes)}" target="_blank" rel="noopener noreferrer">What's new</a>` : '';
    const bar = row.phase === 'downloading' || row.phase === 'verifying'
      ? `<div class="ac-progress${row.progress === null ? ' is-indeterminate' : ''}" role="progressbar" aria-label="Qorqbot download" aria-valuemin="0" aria-valuemax="100"${row.progress === null ? '' : ` aria-valuenow="${row.progress}"`}><i${row.progress === null ? '' : ` style="width:${row.progress}%"`}></i></div>${row.progress === null ? '' : `<p class="ac-percent">${row.progress}%</p>`}` : '';
    const kind = ['download', 'restart'].includes(row.action) ? 'btn-main' : 'btn-line';
    const button = row.action ? `<button type="button" class="${kind} btn-sm" data-update-action="${esc(row.action)}"${row.pending ? ' disabled' : ''}>${esc(row.label)}</button>` : '';
    return `<div class="st-row" data-search="update version download release check now up to date"><div class="st-row-text"><div class="st-label">Update</div><div class="st-help">${esc(row.text)}${notes}</div>${bar}${row.error ? `<p class="ac-error" role="alert">${esc(row.error)}</p>` : ''}</div><div class="st-control">${button}</div></div>`;
  }

  const STEPS = [
    ['stop', 'Closing agent sessions'], ['unpack', 'Unpacking the new version'], ['check', 'Checking the package'],
    ['switch', 'Switching to the new version'], ['setup', 'Setting up'], ['backup', 'Backing up your data'],
    ['database', 'Updating the database'], ['instructions', 'Updating agent instructions'], ['agents', 'Updating agents'],
    ['verify', 'Checking that everything opens'], ['start', 'Starting Qorqbot'],
  ];
  const MARKS = {pending: ['○', 'Pending'], running: ['◌', 'In progress'], done: ['✓', 'Done'],
    failed: ['×', 'Failed'], skipped: ['–', 'Skipped']};
  function steps(view) {
    const incoming = view?.phase === 'installing' && Array.isArray(view.install?.steps) ? view.install.steps : [];
    const states = new Map(incoming.map(step => [step.id, step.state]));
    return STEPS.map(([id, label]) => ({id, label, state: Object.hasOwn(MARKS, states.get(id)) ? states.get(id) : 'pending'}));
  }
  function cardHtml(state) {
    const list = steps(state.view).map(step => `<li data-update-step="${step.id}" data-state="${step.state}"><span class="app-update-mark" aria-hidden="true">${MARKS[step.state][0]}</span><span>${esc(step.label)}</span><span class="ac-sr">${MARKS[step.state][1]}</span></li>`).join('');
    const title = state.version ? `Updating Qorqbot to ${esc(state.version)}` : 'Updating Qorqbot';
    return `<h2 id="app-update-title">${title}</h2>
      <p>Keep this page open. Qorqbot comes back by itself.</p>
      ${state.view?.phase === 'installing' ? '' : '<p class="app-update-restarting" role="status">Restarting…</p>'}
      <ol class="app-update-steps">${list}</ol>
      ${state.stalled ? '<p class="app-update-delay" role="status">This is taking longer than expected. Look at the Qorqbot window, or start Qorqbot again.</p>' : ''}`;
  }
  let cardRoot = null, blocked = [], previousFocus = null;
  function paintCard(state) {
    if (!state.updating) {
      if (cardRoot) {
        cardRoot.remove(); cardRoot = null;
        blocked.forEach(element => { element.inert = false; }); blocked = [];
        if (previousFocus?.isConnected) previousFocus.focus({preventScroll: true});
        previousFocus = null;
      }
      return;
    }
    let created = false;
    if (!cardRoot) {
      previousFocus = document.activeElement;
      cardRoot = document.createElement('div'); cardRoot.className = 'app-update-gate';
      cardRoot.innerHTML = '<section class="onboarding-card app-update-card" role="dialog" aria-modal="true" aria-labelledby="app-update-title" tabindex="-1"></section>';
      document.body.append(cardRoot);
      blocked = [...document.body.children].filter(element => element !== cardRoot && !element.inert);
      blocked.forEach(element => { element.inert = true; });
      created = true;
    }
    const section = cardRoot.querySelector('section');
    section.innerHTML = cardHtml(state);
    if (created) section.focus({preventScroll: true});
  }

  let shared = null, rowHost = null, rowPainted = () => {}, rowFocus = false;
  function paintRow(state) {
    if (!rowHost) return;
    if (!rowHost.isConnected) { rowHost = null; return; }
    // The row is drawn again on every change: a keyboard stays on its button, also after the wait for an answer.
    rowFocus = !!rowHost.contains?.(document.activeElement) || (rowFocus && document.activeElement === document.body);
    rowHost.innerHTML = rowHtml(rowState(state.view, state));
    const button = rowFocus && rowHost.querySelector('[data-update-action]:not(:disabled)');
    if (button) { button.focus({preventScroll: true}); rowFocus = false; }
    rowPainted();
  }
  const sharedController = () => shared || (shared = controller({onChange: state => { paintRow(state); paintCard(state); }}));
  const view = () => sharedController().state.view;
  const refresh = () => sharedController().refresh();
  let startPromise = null;
  function start() {
    if (!startPromise) startPromise = (async () => {
      const first = await refresh();
      if (first?.supported && first.last) {
        notify({update: true, text: lastText(first.last), sub: 'Update', actions: [{label: 'OK', run: () => sharedController().run('dismiss')}]});
      }
      return first;
    })();
    return startPromise;
  }
  function mount(host, {onPaint = () => {}} = {}) {
    rowHost = host; rowPainted = onPaint;
    host.addEventListener('click', event => {
      const button = event.target.closest('[data-update-action]');
      if (button && !button.disabled) void sharedController().run(button.dataset.updateAction);
    });
    paintRow(sharedController().state);
  }

  return {read, act, needsPoll, controller, rowState, rowHtml, steps, cardHtml, view, refresh, start, mount};
})();
if (typeof module !== 'undefined') module.exports = appUpdate;
