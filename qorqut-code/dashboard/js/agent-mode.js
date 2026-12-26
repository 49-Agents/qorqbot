const agentMode = (() => {
  const MANAGED = 'managed', TERMINAL = 'terminal';
  const ROUTE = '/root/agents/runtime';
  const LABEL = 'How agents run';
  const CHOICE = {[MANAGED]: 'Managed sessions (recommended)', [TERMINAL]: 'Terminals (legacy)'};
  const SHORT = {[MANAGED]: 'Managed sessions', [TERMINAL]: 'Terminals'};
  const HELP = {
    [MANAGED]: 'Qorqbot starts and stops each agent’s session for you. You only use Chat.',
    [TERMINAL]: 'Each agent runs in its own terminal on this computer, as in earlier versions. Only Claude Code agents can run this way.',
  };
  const CONFIRM = {
    [TERMINAL]: {title: 'Switch to Terminals?', body: 'Every agent’s session ends now. Each agent that is on starts again in its own terminal, in the same conversation. From then on an agent that is not running in its terminal receives nothing until it is started. You can switch back here at any time.'},
    [MANAGED]: {title: 'Switch to Managed sessions?', body: 'Every agent’s terminal ends now. Agents then start by themselves when you or another agent writes to them, in the same conversation. You can switch back here at any time.'},
  };
  const TRUST = {
    label: 'Let Qorqbot mark each agent’s own folder as trusted in Claude Code',
    help: 'Claude Code asks before it works in a new folder. With this, agents start in their terminals without that question. Nothing else is trusted, and you can turn it off in Settings. Without it, no agent is started for you: you open each agent’s Terminal, run claude and answer Claude Code there.',
  };
  const DONE = {[TERMINAL]: 'Agents now run in terminals.', [MANAGED]: 'Agents now run as managed sessions.'};
  const NO_TMUX = 'Terminals need tmux, which is not installed on this computer.';
  const NO_TMUX_NOW = 'Agents are set to run in terminals, but terminals need tmux, which is not installed on this computer. Choose Managed sessions to carry on.';
  const UNREADABLE = 'Couldn’t read this setting.';
  const SWITCH_FAILED = 'Couldn’t switch. Try again.';
  const SEARCH = `${LABEL} ${HELP[MANAGED]} ${HELP[TERMINAL]} managed sessions terminals legacy tmux mode switch recommended`.toLowerCase();
  const POLL_MS = 2000, POLL_FAILURES = 5, FIRST_READ_MS = 1500, RETRY_MS = [2000, 6000];
  // The page reloads after a switch; a note stays long enough to be read first.
  const RELOAD_MS = 1200, NOTE_RELOAD_MS = 8000;

  const str = value => ['string', 'number'].includes(typeof value) ? String(value).trim() : '';
  const count = value => Number.isFinite(value) && value >= 0 ? Math.floor(value) : 0;
  const listNames = names => names.length < 2 ? names[0] || '' : `${names.slice(0, -1).join(', ')} and ${names.at(-1)}`;
  const namesOf = list => (Array.isArray(list) ? list : [])
    .map(entry => str(entry && typeof entry === 'object' ? entry.name || entry.agent_id : entry)).filter(Boolean);
  const sentence = text => { const clean = str(text).replace(/[.\s]+$/, ''); return clean ? clean.slice(0, 400) + '.' : ''; };
  const objectOf = value => value && typeof value === 'object' ? value : {};
  const isMode = value => value === TERMINAL || value === MANAGED;

  function normalize(raw) {
    const view = objectOf(raw), terminals = objectOf(view.terminals), {switching, last} = view;
    return {
      mode: view.mode === TERMINAL ? TERMINAL : MANAGED,
      terminals: {available: terminals.available === true, reason: str(terminals.reason) || null, detail: str(terminals.detail) || null,
        agents: namesOf(terminals.agents), trusted: terminals.trusted !== false},
      busy: namesOf(view.busy),
      switching: isMode(switching?.to) ? {to: switching.to, step: str(switching.step), done: count(switching.done),
        total: count(switching.total), current: str(switching.current) || null} : null,
      last: last && typeof last === 'object'
        ? {to: isMode(last.to) ? last.to : null, ok: last.ok !== false, message: str(last.message), at: last.at || null} : null,
    };
  }

  function whyNoTerminals({reason, agents}) {
    if (reason === 'codex_agents' && agents.length) {
      const one = agents.length === 1;
      return `${listNames(agents)} ${one ? 'uses' : 'use'} Codex. Only Claude Code agents can run in terminals. Set ${one ? 'it' : 'them'} to Claude Code under Each agent first.`;
    }
    return reason === 'tmux_missing' ? NO_TMUX : 'Terminals can’t be used on this computer right now.';
  }

  // `ui` = {loadError, missing, pending: mode being sent, error, done}; key is hidden|unreadable|ready|switching|done.
  function rowState(rawView, ui = {}) {
    const row = {key: 'ready', label: LABEL, help: '', notice: '', choices: [], progress: null, error: str(ui.error), done: str(ui.done), actions: []};
    if (ui.missing || (!rawView && !ui.loadError)) return {...row, key: 'hidden'};
    if (!rawView) return {...row, key: 'unreadable', notice: UNREADABLE, actions: [{id: 'retry', label: 'Try again'}]};
    const view = normalize(rawView), {available} = view.terminals, managed = view.mode === MANAGED;
    const switching = view.switching || (ui.pending ? {to: ui.pending, step: '', done: 0, total: 0, current: null} : null);
    row.help = HELP[view.mode];
    if (!available) row.notice = managed ? whyNoTerminals(view.terminals) : NO_TMUX_NOW;
    row.choices = [MANAGED, TERMINAL].map(value => ({value, label: CHOICE[value], selected: value === view.mode,
      disabled: !!switching || (value === TERMINAL && managed && !available)}));
    if (switching) {
      const {to, done, total} = switching;
      const of = total ? `: ${Math.min(done, total)} of ${total}` : '';
      row.key = 'switching';
      row.progress = {text: `Switching to ${SHORT[to]}${of}…`, done, total, indeterminate: !total};
    } else if (row.done) row.key = 'done';
    return row;
  }

  // `trust` adds the checkbox of a switch to Terminals whose folders are not trusted yet.
  const confirmText = (to, {trust = false} = {}) => ({...CONFIRM[to === TERMINAL ? TERMINAL : MANAGED], confirm: 'Switch', cancel: 'Not now',
    trust: trust && to === TERMINAL ? {...TRUST} : null});
  const busyText = names => {
    const one = names.length === 1;
    const who = !names.length ? 'Some agents are' : one ? `${names[0]} is` : `${listNames(names)} are`;
    return `${who} in the middle of a turn. Wait for ${one ? 'it' : 'them'} to finish, or switch now and cut the turn off.`;
  };

  const defaultRead = async () => coreData(await api(ROUTE));
  const defaultAct = async (mode, force, trust) => coreData(await post(ROUTE, {mode, ...force && {force: true}, ...trust && {trust: true}}));
  const routeMissing = error => [404, 405].includes(error?.httpStatus);
  const hiddenNow = () => typeof document !== 'undefined' && document.visibilityState === 'hidden';

  // DOM-free. `onDone(text, {note})` fires once when a watched switch (accepted or seen running) succeeds.
  function controller({read = defaultRead, act = defaultAct, onChange = () => {}, onDone = () => {}, live = () => true, view = null,
    delay = POLL_MS, schedule = setTimeout, cancel = clearTimeout, hidden = hiddenNow} = {}) {
    const state = {view: view ? normalize(view) : null, loading: !view, loadError: '', missing: false, pending: null, error: '', done: '', watching: null};
    let timer = null, seq = 0, failures = 0, stopped = false;
    const emit = () => { if (!stopped && live()) onChange(state); };
    const running = () => !!(state.view?.switching || state.watching);
    const unschedule = () => { cancel(timer); timer = null; };
    const settle = () => {
      unschedule();
      if (stopped || !live() || !running() || hidden()) return;
      timer = schedule(() => { timer = null; if (!hidden()) void refresh({quiet: true}); }, delay);
    };
    function finish({mode, last}) {
      const target = state.watching;
      state.watching = null;
      if (last?.ok === false) state.error = sentence(last.message) || SWITCH_FAILED;
      else if (mode !== target) state.error = SWITCH_FAILED;
      else {
        // The server's own note (an agent that could not start) replaces the standard sentence.
        const said = last?.ok && last.to === target ? sentence(last.message) : '';
        const note = said !== DONE[target] ? said : '';
        state.done = note || DONE[target];
        onDone(state.done, {note: !!note});
      }
    }
    function apply(raw, {fromAct = false} = {}) {
      const next = normalize(raw);
      Object.assign(state, {view: next, loading: false, loadError: '', missing: false});
      if (next.switching) Object.assign(state, {watching: next.switching.to, error: '', done: ''});
      // The answer to an accepted request without a running switch is judged by the next read.
      else if (state.watching && !fromAct) finish(next);
    }
    async function refresh({quiet = false} = {}) {
      if (stopped || !live()) return state.view;
      const mine = ++seq, stale = () => mine !== seq || stopped;
      if (!quiet) { state.loading = !state.view; emit(); }
      try {
        const next = await read();
        if (stale()) return state.view;
        failures = 0; apply(next);
      } catch (error) {
        if (stale()) return state.view;
        state.loading = false;
        if (routeMissing(error)) { state.missing = true; state.view = state.watching = null; }
        else if (!quiet || ++failures >= POLL_FAILURES) state.loadError = error?.message || UNREADABLE;
        else {
          emit(); cancel(timer);
          timer = schedule(() => refresh({quiet: true}), delay * 2);
          return state.view;
        }
      }
      emit(); settle();
      return state.view;
    }
    // {ok} or, when agents are mid-turn, {ok: false, refusal: {names, text}} so the caller may repeat with force.
    async function request(to, {force = false, trust = false} = {}) {
      if (state.pending || state.view?.switching) return {ok: false, busy: true};
      Object.assign(state, {pending: to, error: '', done: ''});
      failures = 0; emit();
      let outcome = {ok: true};
      try {
        const next = await act(to, force, trust);
        seq++;
        if (!stopped) {
          const unchanged = !!next && next.changed === false;
          if (unchanged) state.pending = null; else state.watching = to;
          apply(next, {fromAct: !unchanged});
        }
      } catch (error) {
        outcome = {ok: false};
        if (error?.code === 'turns_running') {
          let names = namesOf(error.details?.agents);
          if (!names.length) names = state.view?.busy || [];
          outcome.refusal = {names, text: busyText(names)};
        } else state.error = sentence(error?.serverMessage || error?.message) || SWITCH_FAILED;
      } finally { state.pending = null; }
      emit(); settle();
      return outcome;
    }
    const resume = () => {
      if (stopped || !live() || !running()) return Promise.resolve(state.view);
      failures = 0;
      return refresh({quiet: true});
    };
    const stop = () => { stopped = true; unschedule(); };
    return {state, refresh, request, resume, stop};
  }

  // The page's one answer to "do agents run in terminals?": managed until a read says otherwise.
  let current = MANAGED, latest = null;
  const mode = () => current;
  const terminals = () => current === TERMINAL;
  const view = () => latest;
  function set(raw) {
    const was = current;
    latest = raw ? normalize(raw) : null;
    current = latest?.mode || MANAGED;
    if (was !== current && typeof document !== 'undefined' && typeof CustomEvent === 'function')
      document.dispatchEvent(new CustomEvent('agent-mode-changed', {detail: {mode: current}}));
    return latest;
  }
  async function load({read = defaultRead, timeout = FIRST_READ_MS, retry = RETRY_MS, schedule = setTimeout} = {}) {
    const wait = ms => new Promise(resolve => { schedule(resolve, ms); });
    const reading = (async () => {
      for (let attempt = 0; ; attempt++) {
        try { return void set(await read()); }
        catch (error) {
          if (routeMissing(error)) return void set(null);
          if (attempt >= retry.length) return;
          await wait(retry[attempt]);
        }
      }
    })().catch(() => {});
    await Promise.race([reading, wait(timeout)]);
  }

  const signature = row => JSON.stringify([row.key, row.help, row.notice, row.error, row.done, row.actions, row.choices,
    row.progress && [row.progress.text, row.progress.indeterminate]]);
  function rowHtml(row) {
    const {progress} = row;
    if (row.key === 'unreadable')
      return `<p class="ac-load" data-am-unreadable role="status">${esc(row.notice)} <button type="button" class="btn-line btn-sm" data-am-retry>Try again</button></p>`;
    const buttons = row.choices.map(({value, label, selected, disabled}) => `<button type="button" role="radio" aria-checked="${selected}" data-am-choice="${esc(value)}"${disabled ? ' disabled' : ''}${row.notice && value === TERMINAL ? ' aria-describedby="am-notice"' : ''}>${esc(label)}</button>`).join('');
    let bar = '';
    if (progress) {
      const {done, total, indeterminate} = progress;
      bar = `<div class="ac-progress am-progress${indeterminate ? ' is-indeterminate' : ''}" role="progressbar" aria-label="Switching" aria-valuemin="0" aria-valuemax="${total || 100}"${indeterminate ? '' : ` aria-valuenow="${done}"`}><i${indeterminate ? '' : ` style="width:${Math.round(100 * Math.min(done, total) / total)}%"`}></i></div>`;
    }
    return `<div class="st-row-text"><div class="st-label">${esc(row.label)}</div><div class="st-help" data-am-help>${esc(row.help)}</div>
      ${progress ? `<p class="am-progress-text" data-am-progress-text>${esc(progress.text)}</p>${bar}` : ''}
      ${row.notice ? `<p class="am-notice" id="am-notice" data-am-notice><i class="dot warn"></i>${esc(row.notice)}</p>` : ''}
      ${row.done ? `<p class="am-done" data-am-done role="status"><i class="dot ok"></i>${esc(row.done)}</p>` : ''}
      ${row.error ? `<p class="ac-error am-error" role="alert" data-am-error>${esc(row.error)}</p>` : ''}</div>
      <div class="st-control"><div class="seg am-choice" role="radiogroup" aria-label="${esc(row.label)}">${buttons}</div></div>`;
  }

  function mount(container, options = {}) {
    const root = document.createElement('div');
    root.className = 'am-list';
    root.innerHTML = '<div class="am-body" data-am-body></div><p class="ac-sr" data-am-sr role="status"></p>';
    container.replaceChildren(root);
    container.style.display = 'none';
    const live = () => root.isConnected;
    const body = root.querySelector('[data-am-body]'), announce = root.querySelector('[data-am-sr]');
    const openModal = options.openModal || (spec => modal(spec));
    const reload = options.reload || (ms => { setTimeout(() => location.reload(), ms); });
    let seen = '', lastKey = '';
    function paint(state) {
      if (state.view) set(state.view);
      const row = rowState(state.view, state);
      const {key, progress} = row;
      container.style.display = key === 'hidden' ? 'none' : '';
      if (key === 'hidden') { body.replaceChildren(); seen = ''; lastKey = key; return; }
      const next = signature(row);
      if (next !== seen) {
        const hadFocus = body.contains(document.activeElement) && document.activeElement.closest('button');
        body.innerHTML = key === 'unreadable' ? rowHtml(row)
          : `<div class="st-row am-row" data-am-row data-state="${esc(key)}" data-search="${esc(SEARCH)}">${rowHtml(row)}</div>`;
        if (hadFocus) body.querySelector('button:not([disabled])')?.focus({preventScroll: true});
        if (seen && key !== lastKey) announce.textContent = progress ? progress.text : row.done || row.error || row.notice;
        seen = next; lastKey = key;
      } else if (progress) {
        const text = body.querySelector('[data-am-progress-text]');
        if (text) text.textContent = progress.text;
      }
      options.onChange?.(state.view);
      root.dispatchEvent(new CustomEvent('agent-mode-painted', {bubbles: true}));
    }
    const {read, act, delay, schedule, cancel, hidden} = options;
    const ctl = controller({view: options.view || null, live, onChange: paint, read, act, delay, schedule, cancel, hidden,
      onDone: (_, info) => { reload(info?.note ? NOTE_RELOAD_MS : RELOAD_MS); }});
    async function submit(to, force, trust) {
      const {refusal} = await ctl.request(to, {force, trust});
      if (refusal) ask({title: 'Agents are working', body: busyText(refusal.names), confirm: 'Switch now', cancel: 'Not now'},
        () => { void submit(to, true, trust); });
    }
    function ask({title, body: text, cancel: no, confirm: yes, trust}, onConfirm) {
      const box = trust ? `<label class="am-trust"><input type="checkbox" data-am-trust checked> <span>${esc(trust.label)}</span></label>
        <p class="muted am-trust-help">${esc(trust.help)}</p>` : '';
      openModal({title: esc(title), width: 520, body: `<p>${esc(text)}</p>${box}`, actions: [
        {label: no, quiet: true, onClick: close => close()},
        {label: yes, primary: true, onClick: (close, el) => {
          const checkbox = el?.querySelector?.('[data-am-trust]');
          close();
          onConfirm(!!checkbox?.checked);
        }},
      ]});
    }
    const unlisten = () => document.removeEventListener('visibilitychange', onVisible);
    const onVisible = () => {
      if (!live()) unlisten();
      else if (document.visibilityState === 'visible') void ctl.resume();
    };
    document.addEventListener('visibilitychange', onVisible);
    const stop = () => { ctl.stop(); unlisten(); };
    root.addEventListener('click', event => {
      const button = event.target.closest('[data-am-choice]');
      if (button && !button.disabled) {
        const to = button.dataset.amChoice, {view: shown, pending} = ctl.state;
        if (shown && to !== shown.mode && !pending)
          ask(confirmText(to, {trust: !shown.terminals.trusted}), trust => { void submit(to, false, trust); });
      } else if (event.target.closest('[data-am-retry]')) void ctl.refresh();
    });
    if (options.view) paint(ctl.state);
    void ctl.refresh({quiet: !!options.view});
    return {root, refresh: ctl.refresh, stop, state: ctl.state};
  }

  return {mode, terminals, view, set, load, normalize, rowState, confirmText, busyText, controller, mount,
    MANAGED, TERMINAL, HELP, CHOICE, DONE, POLL_MS, FIRST_READ_MS};
})();
if (typeof module !== 'undefined') module.exports = agentMode;
