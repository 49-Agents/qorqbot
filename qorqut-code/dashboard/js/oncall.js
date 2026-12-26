T_VIEW_LABEL.oncall = 'On-call';
T_VIEW_ICON.oncall = '<svg class="ai" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 14h3a2 2 0 0 1 2 2v3a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-7a9 9 0 0 1 18 0v7a2 2 0 0 1-2 2h-1a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2h3"/></svg>';

const ocDrafts = typeof draftStore === 'function' ? draftStore('qorqut.draft.') : null;
let ocDraft = ocDrafts?.read('oncall') || '';
const ocKeepDraft = text => {
  ocDraft = text;
  ocDrafts?.save('oncall', text);
};
let ocSay = null;
const ocHangUpFailure = error => `Couldn't hang up.${error?.code ? ` ${error.message}` : ''}`;
const ocCall = () => typeof onCallCall !== 'undefined' ? onCallCall : null;
const ocHere = call => !!call && call.here === true && call.phase !== 'off';
const ocWord = call => call.muted && (call.phase === 'listening' || call.phase === 'hearing') ? 'Muted'
  : ({connecting: 'Connecting', listening: 'Listening', hearing: 'Hearing you', thinking: 'Thinking', speaking: 'Speaking',
    ending: 'Ending…'})[call.phase] || '';

function ocEntry(entry) {
  const base = {key: String(entry?.key ?? ''), text: String(entry?.text ?? ''), timestamp: entry?.timestamp ?? null,
    partial: entry?.partial === true};
  if (entry?.speaker === 'note') return {...base, speaker: 'notice', notice: {inputType: String(entry.note_kind || '')}};
  return {...base, speaker: entry?.speaker === 'owner' ? 'user' : 'agent'};
}
function ocMerge(held, page, older) {
  const byKey = new Map(held.map(entry => [entry.key, entry]));
  if (held.length && page.length && older != null && !page.some(entry => byKey.has(entry.key))) return {entries: [...page], reset: true};
  for (const entry of page) byKey.set(entry.key, entry);
  return {entries: [...byKey.values()].sort((a, b) => a.sequence - b.sequence), reset: false};
}
// Adds the replies still being written (`words`: key -> {text, done}); the final entry has the same key.
function ocShown(entries, words) {
  const list = entries.map(ocEntry);
  const at = new Map(list.map((entry, index) => [entry.key, index]));
  for (const [key, {text, done}] of words) {
    const index = at.get(key);
    if (index === undefined) list.push({key, speaker: 'agent', text, timestamp: null, partial: !done});
    else if (list[index].partial && text.length > list[index].text.length) list[index] = {...list[index], text};
  }
  return list;
}

function oncallMount(p) {
  if (p.workspaceRole !== 'ordubashy') return;
  const host = $('#agpad-body', p.el);
  if (!host) return;
  host.classList.add('oncall-host');
  const shell = document.createElement('div');
  // The second class is for the phone styles.
  shell.className = 'oncall global-agent-session';
  shell.setAttribute('aria-label', 'On-call');
  shell.innerHTML = '<div class="chat agentchat"><div class="gchat"></div></div>';
  host.replaceChildren(shell);
  const root = shell.querySelector('.gchat');
  const line = document.createElement('div');
  line.className = 'gchat-session oncall-line';
  line.innerHTML = `<span class="gchat-working-tag" role="img" aria-label="On-call is working" hidden><span class="gchat-working-dots" aria-hidden="true"><i></i><i></i><i></i></span></span>
    <span class="gchat-session-text" role="status">Loading…</span>
    <button type="button" class="btn-line btn-sm mchat-stop oncall-mute" hidden>Mute</button>
    <button type="button" class="btn-line btn-sm mchat-stop oncall-toggle" disabled>Call</button>`;
  const [statusText, dots, mute, toggle] = ['.gchat-session-text', '.gchat-working-tag', '.oncall-mute', '.oncall-toggle']
    .map(selector => line.querySelector(selector));
  const call = ocCall();
  let callState = call?.state || null;
  const words = new Map();
  const chat = {loaded: false, active: false, starting: false, session: null, working: false, activity: '', models: [],
    model: '', entries: [], older: null, olderLoaded: false, pending: [], attempt: null, sending: false, stopping: false,
    interrupting: false, banner: null, loading: false, again: false, olderBusy: false, generation: 0, dead: false,
    reconnecting: false, voiceProblem: '', call: false};
  let stream = null, retryTimer = null, retryDelay = 1000, activityLine = null, activityText = null, picker = null, pickerSeen = '';
  let unsubscribe = null, unlisten = null;
  const live = () => !chat.dead && shell.isConnected;
  const running = () => chat.active || chat.starting || ocHere(callState);

  const shownModel = () => (running() && chat.session?.model) || chat.model;
  function paintPicker() {
    if (!picker) return;
    const fixed = running();
    const seen = JSON.stringify([chat.models, chat.defaultModel, shownModel(), fixed]);
    if (seen === pickerSeen) return;
    pickerSeen = seen;
    void picker.reload().then(() => {
      const pill = picker?.el.querySelector('.gchat-model');
      if (!pill) return;
      pill.disabled = fixed;
      if (fixed) pill.title = 'The model is fixed while On-call runs.';
    });
  }
  const banner = () => chat.banner
    || {text: callState?.problem || (chat.call && chat.active && chat.voiceProblem ? chat.voiceProblem : ''), role: 'status'};
  function paint(scroll = 'preserve') {
    if (chat.dead) return;
    const on = chat.active && !chat.stopping, here = ocHere(callState), starting = chat.starting && !chat.stopping;
    if (activityLine) {
      activityLine.hidden = !(on && chat.working);
      activityText.textContent = chat.activity || 'Working…';
    }
    shell.dataset.state = starting ? 'starting' : chat.active ? 'on' : 'off';
    shell.dataset.call = here ? 'here' : '';
    statusText.textContent = here ? ocWord(callState) : !chat.loaded ? 'Loading…' : chat.stopping ? 'Stopping…'
      : starting ? 'Connecting' : chat.active ? (chat.call ? 'On a call in another tab.' : 'On-call is on') : 'On-call is off';
    const up = running();
    toggle.textContent = up ? 'Hang up' : 'Call';
    toggle.disabled = callState?.phase === 'ending' || (!here && (!chat.loaded || chat.stopping));
    toggle.classList.toggle('btn-main', !up);
    toggle.classList.toggle('btn-line', up);
    mute.hidden = !here;
    mute.textContent = callState?.muted ? 'Unmute' : 'Mute';
    mute.setAttribute('aria-pressed', String(!!callState?.muted));
    const busy = here ? ['connecting', 'thinking', 'speaking'].includes(callState.phase) : starting || chat.working;
    dots.hidden = !busy || (!!activityLine && !activityLine.hidden);
    paintPicker();
    const entries = ocShown(chat.entries, words);
    const connecting = here ? callState.phase === 'connecting' : starting;
    view.render({
      entries,
      pending: chat.pending.map(xcPendingItem),
      composer: {inputDisabled: !on, sendDisabled: !on || chat.sending,
        disabledReason: chat.starting ? 'On-call is starting.' : 'Press Call to talk to On-call.',
        stop: on && (chat.working || (here && callState.voice)), stopDisabled: chat.interrupting, stopTitle: 'Stop this reply',
        placeholder: on ? 'Message On-call…' : 'On-call is off'},
      older: {visible: chat.older != null, disabled: chat.olderBusy},
      banner: banner(),
      empty: {text: entries.length || chat.pending.length || !chat.loaded ? ''
        : connecting ? 'Connecting…' : chat.active ? 'On-call is listening. Ask it anything.' : 'Press Call to begin.'},
    }, {scroll});
  }
  // `again` adds "Try again"; a `load` message goes away on the next successful read.
  function showBanner(text, {error = false, again = null, load = false} = {}) {
    chat.banner = text ? {text, role: error ? 'alert' : 'status', load, actions: again ? [{label: 'Try again', run: again}] : []} : null;
    if (!chat.dead) view.render({banner: banner()});
  }
  const loadFailed = (error, again) => showBanner(uiFailure(error, {load: true}), {error: true, again, load: true});
  const fail = error => showBanner(uiFailure(error), {error: true});
  const clearLoadBanner = () => { if (chat.banner?.load) chat.banner = null; };

  function applyState(data) {
    const session = data?.session || null;
    if (chat.session?.id && session?.id !== chat.session.id) {
      Object.assign(chat, {entries: [], older: null, olderLoaded: false, pending: [], attempt: null});
      words.clear();
    }
    Object.assign(chat, {loaded: true, session, active: data?.active === true, starting: data?.starting === true,
      working: data?.working === true, activity: typeof data?.activity === 'string' ? data.activity : '',
      models: Array.isArray(data?.models) ? data.models : [], defaultModel: String(data?.default_model || ''), call: data?.call === true,
      voiceProblem: data?.voice === 'unavailable' ? String(data.voice_problem || 'The voice is not available. On-call answers in text.') : ''});
    if (!chat.models.some(model => model.id === chat.model)) chat.model = String(data?.default_model || chat.models[0]?.id || '');
    const merged = ocMerge(chat.entries, data?.entries || [], data?.older ?? null);
    chat.entries = merged.entries;
    if (merged.reset) chat.olderLoaded = false;
    if (!chat.olderLoaded) chat.older = data?.older ?? null;
    const shown = new Set(chat.entries.map(entry => entry.key));
    chat.pending = xcPrunePending(chat.pending, chat.entries.map(ocEntry), chat.working, Date.now())
      .filter(item => !shown.has(item.messageKey));
    for (const entry of chat.entries) if (!entry.partial) words.delete(entry.key);
  }
  async function load(scroll = 'auto') {
    if (chat.dead) return;
    if (chat.loading) {
      chat.again = true;
      return;
    }
    chat.loading = true;
    const generation = chat.generation;
    try {
      const data = coreData(await api('/root/oncall'));
      if (!live()) return;
      if (generation !== chat.generation) chat.again = true;
      else {
        clearLoadBanner();
        applyState(data);
        paint(scroll);
      }
    } catch (error) {
      if (live()) loadFailed(error, () => load(scroll));
    } finally {
      chat.loading = false;
      if (chat.again && live()) {
        chat.again = false;
        void load();
      }
    }
  }
  async function loadOlder() {
    if (chat.dead || chat.olderBusy || chat.older == null) return;
    chat.olderBusy = true;
    paint();
    const session = chat.session?.id;
    try {
      const data = coreData(await api(`/root/oncall/history?before=${encodeURIComponent(chat.older)}&limit=10`));
      if (!live() || session !== chat.session?.id) return;
      chat.entries = ocMerge(chat.entries, data.entries || [], null).entries;
      chat.olderLoaded = true;
      chat.older = data.older ?? null;
      clearLoadBanner();
      paint('prepend');
    } catch (error) {
      if (live()) loadFailed(error, loadOlder);
    } finally {
      chat.olderBusy = false;
      if (live()) paint();
    }
  }

  // Without this tab's call, the routes start and stop.
  async function startOrStop() {
    if (chat.dead || (chat.stopping && !ocHere(callState))) return;
    const stopping = running(), flag = stopping ? 'stopping' : 'starting';
    chat.generation += 1;
    chat[flag] = true;
    showBanner('');
    const generation = chat.generation;
    const stale = () => !live() || generation !== chat.generation;
    try {
      // Straight from the click: the browser opens the microphone and plays sound only from there.
      const action = !call ? null : !stopping ? call.start(chat.model ? {model: chat.model} : {})
        : ocHere(callState) ? call.hangUp() : null;
      paint();
      const data = action ? await action
        : coreData(await post(`/root/oncall/${stopping ? 'stop' : 'start'}`, stopping || !chat.model ? {} : {model: chat.model}));
      if (stale()) return;
      chat.generation += 1;
      if (stopping || action) chat[flag] = false;
      if (action) {
        paint();
        void load('bottom');
      } else {
        applyState(data);
        paint('bottom');
      }
      if (!stopping) view.focusComposer();
    } catch (error) {
      if (stale()) return;
      chat.generation += 1;
      chat[flag] = false;
      if (error?.code !== 'already_active') {
        let text;
        if (stopping) text = ocHangUpFailure(error);
        else if (callState?.problem) text = `${callState.problem} Press Call again.`;
        else {
          let why = String(error?.serverMessage || '').trim();
          if (why.length > 240 || why.startsWith('On-call could not be started') || FAILURE_TECHNICAL.test(why)) why = '';
          if (why && !/[.!?]$/.test(why)) why += '.';
          text = `${why} On-call could not start. Press Call again.`.trim();
        }
        showBanner(text, {error: true});
      }
      paint();
      void load();
    }
  }

  async function submit(text, again = null) {
    const typed = again ? again.text : String(text ?? '');
    if (chat.dead || chat.sending || !chat.active || !typed.trim()) return;
    let item = again;
    if (!item) {
      chat.attempt = xcAttempt(chat.attempt, typed, newRequestId);
      item = {key: chat.attempt.key, attempt: chat.attempt, text: typed, shown: typed};
      view.setDraft('');
      ocKeepDraft('');
    }
    Object.assign(item, {state: 'sending', match: typed,
      base: chat.entries.filter(entry => entry.speaker === 'owner' && entry.text.trim() === typed.trim()).length});
    if (!chat.pending.includes(item)) chat.pending = [...chat.pending, item];
    chat.sending = true;
    showBanner('');
    if (ocHere(callState)) call.said(typed);
    paint('auto');
    view.scrollToBottom();
    const generation = chat.generation;
    try {
      const data = coreData(await post('/root/oncall/messages', {text: typed, idempotency_key: item.attempt.key}));
      if (!live()) return;
      if (chat.attempt === item.attempt) chat.attempt = null;
      Object.assign(item, {state: 'sent', sentAt: Date.now(), messageKey: data.message_key});
      if (generation === chat.generation) applyState(data);
    } catch (error) {
      item.state = 'failed';
      if (live()) {
        fail(error);
        void load();
      }
    } finally {
      chat.sending = false;
      if (live()) paint('auto');
    }
  }
  async function interrupt() {
    if (chat.dead || chat.interrupting) return;
    chat.interrupting = true;
    if (ocHere(callState)) call.said('');
    paint();
    try {
      coreData(await post('/root/oncall/interrupt', {}));
    } catch (error) {
      if (live()) fail(error);
    } finally {
      chat.interrupting = false;
      if (live()) {
        paint();
        void load();
      }
    }
  }

  function onEvent(type, data) {
    if (!live()) return;
    if (type === 'changed') void load();
    else if (type === 'words') {
      const word = typeof data === 'string' ? JSON.parse(data) : data;
      if (!word?.key || !word.text) return;
      words.set(String(word.key), {text: String(word.text), done: word.done === true});
      paint('auto');
    } else if (type === 'open') {
      retryDelay = 1000;
      if (!chat.reconnecting) return;
      chat.reconnecting = false;
      showBanner('');
      void load();
    } else if (type === 'error') {
      chat.reconnecting = true;
      showBanner('Reconnecting…');
    }
  }
  function connect() {
    stream?.close();
    stream = null;
    if (!live()) return;
    const source = stream = new EventSource(evUrl('/root/oncall/events'));
    source.addEventListener('open', () => onEvent('open'));
    source.addEventListener('changed', () => onEvent('changed'));
    source.addEventListener('words', event => onEvent('words', event.data));
    source.onerror = () => {
      if (!live()) return;
      onEvent('error');
      if (source.readyState !== EventSource.CLOSED) return;
      stream = null;
      clearTimeout(retryTimer);
      retryTimer = setTimeout(connect, retryDelay);
      retryDelay = Math.min(retryDelay * 2, 15000);
    };
  }
  const onVisibility = () => { if (!document.hidden && live()) void load(); };

  const view = mountChatView(root, {
    footer: line, logLabel: 'On-call conversation', composerLabel: 'Message On-call', placeholder: 'Message On-call…', maxLength: 20000,
    olderOnScroll: true,
    onSubmit: text => { void submit(text); },
    onDraft: () => { ocKeepDraft(view.getDraft()); },
    onPendingAction: (action, key) => {
      const item = chat.pending.find(held => held.key === key);
      if (!item || item.state !== 'failed') return;
      if (action === 'resend') void submit(null, item);
      else if (action === 'dismiss') {
        chat.pending = chat.pending.filter(held => held !== item);
        paint();
      }
    },
    onOlder: () => { void loadOlder(); },
    onStop: () => { void interrupt(); },
  });
  const form = view.elements?.composer;
  if (form) {
    activityLine = document.createElement('div');
    activityLine.className = 'mchat-activity oncall-activity';
    activityLine.setAttribute('role', 'status');
    activityLine.hidden = true;
    activityLine.innerHTML = '<span class="mchat-dots" aria-hidden="true"><i></i><i></i><i></i></span><span class="mchat-activity-text"></span>';
    activityText = activityLine.lastElementChild;
    form.before(activityLine);
  }
  if (form && typeof chatModelPicker !== 'undefined') {
    const chosen = model => model === chat.defaultModel ? '' : model;
    picker = chatModelPicker.mount({base: '/root/oncall', label: 'On-call',
      read: async path => path.endsWith('/models')
        ? {client: 'claude', current: {}, models: chat.models.map(model => ({id: String(model.id), label: String(model.name || model.id),
          default: model.id === chat.defaultModel, efforts: []}))}
        : {model: chosen(shownModel())},
      write: async (_, body) => {
        chat.model = body.model || chat.defaultModel;
        return {model: chosen(chat.model), applied: false};
      },
      onError: text => showBanner(text, {error: true})});
    form.insertBefore(picker.el, form.querySelector('.gchat-wave, .gchat-attach, .gchat-mic, .gchat-send'));
  }
  view.setDraft(ocDraft);
  const say = text => showBanner(text, {error: true});
  ocSay = say;
  toggle.onclick = () => { void startOrStop(); };
  mute.onclick = () => call?.setMuted(!callState?.muted);
  document.addEventListener('visibilitychange', onVisibility);
  if (call) {
    let seen = '';
    unsubscribe = call.subscribe(next => {
      callState = next;
      const now = JSON.stringify([next.phase, next.here, next.muted, next.voice, next.problem]);
      if (now === seen) return;
      seen = now;
      paint();
    });
    unlisten = call.events(onEvent);
  }
  p.workspaceDispose = () => {
    if (chat.dead) return;
    chat.dead = true;
    if (ocSay === say) ocSay = null;
    stream?.close();
    unsubscribe?.();
    unlisten?.();
    clearTimeout(retryTimer);
    document.removeEventListener('visibilitychange', onVisibility);
    activityLine?.remove();
    picker?.dispose();
    view.dispose();
    shell.remove();
    host.classList.remove('oncall-host');
    ocBarCheck();
  };
  paint('bottom');
  void load('bottom');
  if (!call) connect();
}

function ocControlsSeen() {
  const controls = document.querySelectorAll('.oncall-line .oncall-mute, .oncall-line .oncall-toggle');
  return controls.length === 2 && [...controls].every(control => {
    const box = control.getBoundingClientRect();
    return box.width > 0 && box.height > 0 && getComputedStyle(control).visibility !== 'hidden'
      && control.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
  });
}
let ocBarCheck = () => {};
// A failed Hang up keeps the bar until it is closed or the pane is seen.
function ocBarWatch(call) {
  let bar = null, timer = null, watch = null, failed = '';
  const time = () => {
    if (failed) return;
    const seconds = Math.max(0, Math.floor((Date.now() - (call.state.startedAt || Date.now())) / 1000));
    bar.querySelector('.oncall-bar-time').textContent = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
  };
  function fill() {
    const part = selector => bar.querySelector(selector);
    const write = (node, text) => { if (node.textContent !== text) node.textContent = text; };
    write(part('.oncall-bar-state'), failed || ocWord(call.state));
    bar.classList.toggle('oncall-bar-failed', !!failed);
    const mute = part('[data-oncall="mute"]'), muted = !!call.state.muted;
    part('.oncall-bar-time').hidden = mute.hidden = !!failed;
    part('[data-oncall="close"]').hidden = !failed;
    write(part('[data-oncall="hang-up"]'), failed ? 'Try again' : 'Hang up');
    if (mute.getAttribute('aria-pressed') === String(muted)) return;
    mute.textContent = muted ? 'Unmute' : 'Mute';
    mute.setAttribute('aria-pressed', String(muted));
  }
  function place() {
    if ((!ocHere(call.state) && !failed) || ocControlsSeen()) {
      failed = '';
      if (!bar) return;
      clearInterval(timer);
      bar.remove();
      bar = null;
      document.body.classList.remove('oncall-calling');
      return;
    }
    if (bar) return;
    bar = document.createElement('div');
    bar.className = 'oncall-bar';
    bar.setAttribute('role', 'region');
    bar.setAttribute('aria-label', 'On-call');
    bar.innerHTML = `<span class="oncall-bar-state" role="status"></span><span class="oncall-bar-time"></span>
      <button type="button" class="btn-line btn-sm mchat-stop" data-oncall="mute">Mute</button>
      <button type="button" class="btn-line btn-sm mchat-stop" data-oncall="hang-up">Hang up</button>
      <button type="button" class="oncall-bar-close" data-oncall="close" aria-label="Close message" hidden>×</button>`;
    bar.addEventListener('click', event => {
      const button = event.target.closest('[data-oncall]'), action = button?.dataset.oncall;
      if (action === 'mute') call.setMuted(!call.state.muted);
      else if (action === 'close') {
        failed = '';
        paint(call.state);
      } else if (action === 'hang-up') {
        button.disabled = true;
        void Promise.resolve(call.hangUp()).then(() => { failed = ''; }, error => {
          failed = ocHangUpFailure(error);
          ocSay?.(failed);
        }).finally(() => {
          button.disabled = false;
          paint(call.state);
        });
      }
    });
    document.body.append(bar);
    document.body.classList.add('oncall-calling');
    fill();
    time();
    timer = setInterval(time, 1000);
  }
  function paint(state) {
    if (ocHere(state) && state.phase !== 'ending') failed = '';
    if (!ocHere(state) && !failed) {
      clearInterval(watch);
      watch = null;
    } else watch ||= setInterval(place, 250);
    // Deferred: the pane, also a listener, must show its Mute first.
    queueMicrotask(() => {
      place();
      if (bar) fill();
    });
  }
  ocBarCheck = place;
  call.subscribe(paint);
  paint(call.state);
}
if (ocCall()) ocBarWatch(ocCall());
