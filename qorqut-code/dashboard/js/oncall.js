// On-call: the owner's short-lived agent, in a tab beside Ordubashy's chat. It exists only between Call and Hang up. The
// pane is Ordubashy's chat (its classes, the shared view in js/chat-view.js, the model pill of js/chat-model-picker.js); the
// call controls sit on the session line by the composer. `onCallCall` (js/oncall-call.js) is the call itself; without it the
// pane works in text. While a call runs in this tab and these controls are off screen, a bar shows it. Leaving the tab never
// ends a session.
const OC_ENDPOINT = '/root/oncall';
const OC_OLDER = 10;            // one older page per scroll to the top
const OC_MAX = 20000;           // the composer's limit; the server checks the text again

T_VIEW_LABEL.oncall = 'On-call';
T_VIEW_ICON.oncall = '<svg class="ai" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 14h3a2 2 0 0 1 2 2v3a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-7a9 9 0 0 1 18 0v7a2 2 0 0 1-2 2h-1a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2h3"/></svg>';

// Unsent text survives leaving the tab, and a reload.
const ocDrafts = typeof draftStore === 'function' ? draftStore('qorqut.draft.') : null;
let ocDraft = ocDrafts?.read('oncall') || '';
const ocKeepDraft = text => { ocDraft = text; ocDrafts?.save('oncall', text); };
let ocSay = null;               // the pane's message line, while it is mounted
const ocHangUpFailure = error => `Couldn't hang up.${error?.code ? ` ${error.message}` : ''}`;
const ocCall = () => typeof onCallCall !== 'undefined' ? onCallCall : null;
const OC_PHASES = {connecting: 'Connecting', listening: 'Listening', hearing: 'Hearing you', thinking: 'Thinking',
  speaking: 'Speaking', ending: 'Ending…'};
const ocHere = call => !!call && call.here === true && call.phase !== 'off';
// The plain word for the call in this tab. Muted says so whenever the microphone would be what matters.
const ocWord = call => call.muted && (call.phase === 'listening' || call.phase === 'hearing') ? 'Muted' : OC_PHASES[call.phase] || '';

// One entry (HTTP.md) as the shared view's entry.
function ocEntry(entry) {
  const base = {key: String(entry?.key ?? ''), text: String(entry?.text ?? ''), timestamp: entry?.timestamp ?? null,
    partial: entry?.partial === true};
  // A feed note is something that happened beside the call, never a message of the owner's or of On-call's. It has no
  // heading: its sentence says what it is.
  if (entry?.speaker === 'note') return {...base, speaker: 'notice', notice: {inputType: String(entry.note_kind || '')}};
  return {...base, speaker: entry?.speaker === 'owner' ? 'user' : 'agent'};
}

// The held conversation with a newer page folded in: a held entry is updated in place, in the order of `sequence`. A page
// that shares nothing with what is held, with older entries behind it, left a gap: it replaces what is held.
function ocMerge(held, page, older) {
  const keys = new Set(held.map(entry => entry.key));
  if (held.length && page.length && older != null && !page.some(entry => keys.has(entry.key))) return {entries: [...page], reset: true};
  const byKey = new Map(held.map(entry => [entry.key, entry]));
  for (const entry of page) byKey.set(entry.key, entry);
  return {entries: [...byKey.values()].sort((a, b) => a.sequence - b.sequence), reset: false};
}

// The held entries with the words still being written (`words` events) folded in: the entry that arrives later has the
// same key and takes over.
function ocShown(entries, words) {
  const list = entries.map(ocEntry);
  const at = new Map(list.map((entry, index) => [entry.key, index]));
  for (const [key, word] of words) {
    const index = at.get(key);
    if (index === undefined) list.push({key, speaker: 'agent', text: word.text, timestamp: null, partial: !word.done});
    else if (list[index].partial && word.text.length > list[index].text.length) list[index] = {...list[index], text: word.text};
  }
  return list;
}

// A sent message stops being pending when the conversation shows it.
function ocPrune(pending, entries, working, now = Date.now()) {
  const shown = new Set(entries.map(entry => entry.key));
  return xcPrunePending(pending, entries.map(ocEntry), working, now).filter(item => !shown.has(item.messageKey));
}

// Why a Call did not start. The server's own sentence goes first when a person can read it and it adds something.
function ocStartFailure(error, problem = '') {
  if (problem) return `${problem} Press Call again.`;
  let why = String(error?.serverMessage || '').trim();
  if (why.length > 240 || why.startsWith('On-call could not be started') || FAILURE_TECHNICAL.test(why)) why = '';
  if (why && !/[.!?]$/.test(why)) why += '.';
  return `${why} On-call could not start. Press Call again.`.trim();
}

function oncallMount(p) {
  if (p.workspaceRole !== 'ordubashy') return;
  const host = $('#agpad-body', p.el);
  if (!host) return;
  host.classList.add('oncall-host');
  const shell = document.createElement('div');
  shell.className = 'oncall global-agent-session';   // the second class brings the phone rules of Ordubashy's chat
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
  const statusText = line.querySelector('.gchat-session-text'), dots = line.querySelector('.gchat-working-tag');
  const mute = line.querySelector('.oncall-mute'), toggle = line.querySelector('.oncall-toggle');
  const call = ocCall();
  let callState = call?.state || null;
  const words = new Map();       // key -> {text, done}: replies still being written

  const chat = {loaded: false, active: false, starting: false, session: null, working: false, activity: '', models: [],
    model: '', entries: [], older: null, olderLoaded: false, pending: [], attempt: null, sending: false, stopping: false,
    interrupting: false, banner: null, loading: false, again: false, olderBusy: false, generation: 0, dead: false,
    reconnecting: false, voiceProblem: '', call: false};
  let stream = null, retryTimer = null, retryDelay = 1000, activityLine = null, activityText = null, picker = null, pickerSeen = '';
  let unsubscribe = null, unlisten = null;
  const live = () => !chat.dead && shell.isConnected;
  const running = () => chat.active || chat.starting || ocHere(callState);

  // The model and effort pill of Ordubashy's composer, fed from the state instead of the client's own lists. The running
  // session's model is fixed; while off the choice is for the next Call.
  const shownModel = () => (running() && chat.session?.model) || chat.model;
  function paintPicker() {
    if (!picker) return;
    const seen = JSON.stringify([chat.models, chat.defaultModel, shownModel(), running()]);
    if (seen === pickerSeen) return;
    pickerSeen = seen;
    const fixed = running();
    void picker.reload().then(() => {
      const pill = picker?.el.querySelector('.gchat-model');
      if (!pill) return;
      pill.disabled = fixed;
      if (fixed) pill.title = 'The model is fixed while On-call runs.';
    });
  }
  // Why the call is text only, or has no spoken answers. An error of this page's own comes first.
  const problem = () => callState?.problem
    || (chat.call && chat.active && chat.voiceProblem ? chat.voiceProblem : '');
  const banner = () => chat.banner || {text: problem(), role: 'status'};
  const paintBanner = () => view.render({banner: banner()});
  function paintLine() {
    const here = ocHere(callState);
    const on = running();
    const starting = chat.starting && !chat.stopping;
    shell.dataset.state = starting ? 'starting' : chat.active ? 'on' : 'off';
    shell.dataset.call = here ? 'here' : '';
    statusText.textContent = here ? ocWord(callState) : !chat.loaded ? 'Loading…' : chat.stopping ? 'Stopping…'
      : starting ? 'Connecting' : chat.active ? (chat.call ? 'On a call in another tab.' : 'On-call is on') : 'On-call is off';
    toggle.textContent = on ? 'Hang up' : 'Call';
    toggle.disabled = callState?.phase === 'ending' || (!here && (!chat.loaded || chat.stopping));
    toggle.classList.toggle('btn-main', !on);
    toggle.classList.toggle('btn-line', on);
    mute.hidden = !here;
    mute.textContent = callState?.muted ? 'Unmute' : 'Mute';
    mute.setAttribute('aria-pressed', String(!!callState?.muted));
    const busy = here ? ['connecting', 'thinking', 'speaking'].includes(callState.phase) : starting || chat.working;
    dots.hidden = !busy || (!!activityLine && !activityLine.hidden);
  }
  function paint(scroll = 'preserve') {
    if (chat.dead) return;
    const on = chat.active && !chat.stopping;
    if (activityLine) {
      activityLine.hidden = !(on && chat.working);
      activityText.textContent = chat.activity || 'Working…';
    }
    paintLine();
    paintPicker();
    const entries = ocShown(chat.entries, words);
    const connecting = ocHere(callState) ? callState.phase === 'connecting' : chat.starting && !chat.stopping;
    view.render({
      entries,
      pending: chat.pending.map(xcPendingItem),
      composer: {inputDisabled: !on, sendDisabled: !on || chat.sending,
        disabledReason: chat.starting ? 'On-call is starting.' : 'Press Call to talk to On-call.',
        stop: on && (chat.working || (ocHere(callState) && callState.voice)), stopDisabled: chat.interrupting, stopTitle: 'Stop this reply',
        placeholder: on ? 'Message On-call…' : 'On-call is off'},
      older: {visible: chat.older != null, disabled: chat.olderBusy},
      banner: banner(),
      empty: {text: entries.length || chat.pending.length || !chat.loaded ? ''
        : connecting ? 'Connecting…' : chat.active ? 'On-call is listening. Ask it anything.' : 'Press Call to begin.'},
    }, {scroll});
  }
  // `again` puts a "Try again" button beside the words; `load` marks words that a later successful read takes away.
  function showBanner(text, {error = false, again = null, load = false} = {}) {
    chat.banner = text ? {text, role: error ? 'alert' : 'status', load, actions: again ? [{label: 'Try again', run: again}] : []} : null;
    if (!chat.dead) paintBanner();
  }

  function applyState(data) {
    const session = data?.session || null;
    // Another Start is another conversation: nothing of the last one stays.
    if (chat.session?.id && session?.id !== chat.session.id) {
      Object.assign(chat, {entries: [], older: null, olderLoaded: false, pending: [], attempt: null});
      words.clear();
    }
    chat.loaded = true;
    chat.session = session;
    chat.active = data?.active === true;
    chat.starting = data?.starting === true;
    chat.working = data?.working === true;
    chat.activity = typeof data?.activity === 'string' ? data.activity : '';
    chat.models = Array.isArray(data?.models) ? data.models : [];
    chat.defaultModel = String(data?.default_model || '');
    chat.call = data?.call === true;
    chat.voiceProblem = data?.voice === 'unavailable' ? String(data.voice_problem || 'The voice is not available. On-call answers in text.') : '';
    if (!chat.models.some(model => model.id === chat.model)) chat.model = String(data?.default_model || chat.models[0]?.id || '');
    const merged = ocMerge(chat.entries, data?.entries || [], data?.older ?? null);
    chat.entries = merged.entries;
    if (merged.reset) chat.olderLoaded = false;
    // Once older pages are held, the oldest of them decides where the next one starts.
    if (!chat.olderLoaded) chat.older = data?.older ?? null;
    chat.pending = ocPrune(chat.pending, chat.entries, chat.working);
    for (const entry of chat.entries) if (!entry.partial) words.delete(entry.key);
  }
  async function load(scroll = 'auto') {
    if (chat.dead) return;
    if (chat.loading) { chat.again = true; return; }
    chat.loading = true;
    const generation = chat.generation;
    try {
      const data = coreData(await api(OC_ENDPOINT));
      if (!live()) return;
      // A read begun before a Start or Stop answered says nothing about now.
      if (generation !== chat.generation) chat.again = true;
      else { if (chat.banner?.load) chat.banner = null; applyState(data); paint(scroll); }
    } catch (error) {
      if (live()) showBanner(uiFailure(error, {load: true}), {error: true, again: () => load(scroll), load: true});
    } finally {
      chat.loading = false;
      if (chat.again && live()) { chat.again = false; void load(); }
    }
  }
  async function loadOlder() {
    if (chat.dead || chat.olderBusy || chat.older == null) return;
    chat.olderBusy = true;
    paint();
    const session = chat.session?.id;
    try {
      const data = coreData(await api(`${OC_ENDPOINT}/history?before=${encodeURIComponent(chat.older)}&limit=${OC_OLDER}`));
      if (!live() || session !== chat.session?.id) return;
      chat.entries = ocMerge(chat.entries, data.entries || [], null).entries;
      chat.olderLoaded = true;
      chat.older = data.older ?? null;
      if (chat.banner?.load) chat.banner = null;
      paint('prepend');
    } catch (error) {
      if (live()) showBanner(uiFailure(error, {load: true}), {error: true, again: loadOlder, load: true});
    } finally {
      chat.olderBusy = false;
      if (live()) paint();
    }
  }

  // Call and Hang up. A call of this tab belongs to `onCallCall`; anything else (a session of another tab, a page without
  // the call) is started and stopped by its route.
  async function startOrStop() {
    if (chat.dead || (chat.stopping && !ocHere(callState))) return;
    const stopping = running();
    chat.generation += 1;
    if (stopping) chat.stopping = true;
    else chat.starting = true;
    showBanner('');
    const generation = chat.generation;
    let done;
    try {
      // Called directly in the click: the browser opens the microphone and plays sound only from there.
      const action = call && stopping && ocHere(callState) ? call.hangUp()
        : call && !stopping ? call.start(chat.model ? {model: chat.model} : {})
        : null;
      paint();
      done = action ? await action : coreData(await post(`${OC_ENDPOINT}/${stopping ? 'stop' : 'start'}`,
        stopping || !chat.model ? {} : {model: chat.model}));
      // A Hang up pressed while this Call was still out has the last word.
      if (!live() || generation !== chat.generation) return;
      chat.generation += 1;
      if (stopping) chat.stopping = false;
      else if (action) chat.starting = false;
      if (action) { paint(); void load('bottom'); }
      else { applyState(done); paint('bottom'); }
      if (!stopping) view.focusComposer();
    } catch (error) {
      if (!live() || generation !== chat.generation) return;
      chat.generation += 1;
      if (stopping) chat.stopping = false;
      else chat.starting = false;
      if (error?.code !== 'already_active') showBanner(stopping ? ocHangUpFailure(error) : ocStartFailure(error, callState?.problem), {error: true});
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
    // In a call, typing stops what is being spoken, and the answer is spoken.
    if (ocHere(callState)) call.said(typed);
    paint('auto');
    view.scrollToBottom();
    const generation = chat.generation;
    try {
      const data = coreData(await post(`${OC_ENDPOINT}/messages`, {text: typed, idempotency_key: item.attempt.key}));
      if (!live()) return;
      if (chat.attempt === item.attempt) chat.attempt = null;
      Object.assign(item, {state: 'sent', sentAt: Date.now(), messageKey: data.message_key});
      if (generation === chat.generation) applyState(data);
    } catch (error) {
      item.state = 'failed';
      if (live()) { showBanner(uiFailure(error), {error: true}); void load(); }
    } finally {
      chat.sending = false;
      if (live()) paint('auto');
    }
  }
  function pendingAction(action, key) {
    const item = chat.pending.find(held => held.key === key);
    if (!item || item.state !== 'failed') return;
    if (action === 'resend') void submit(null, item);
    else if (action === 'dismiss') { chat.pending = chat.pending.filter(held => held !== item); paint(); }
  }
  async function interrupt() {
    if (chat.dead || chat.interrupting) return;
    chat.interrupting = true;
    // In a call, Stop silences the voice too.
    if (ocHere(callState)) call.said('');
    paint();
    try {
      coreData(await post(`${OC_ENDPOINT}/interrupt`, {}));
    } catch (error) {
      if (live()) showBanner(uiFailure(error), {error: true});
    } finally {
      chat.interrupting = false;
      if (live()) { paint(); void load(); }
    }
  }

  // The stream says only that something moved, and the words of a reply as they are written. `onCallCall` holds the page's
  // one stream; without it the pane holds its own.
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
    const source = new EventSource(evUrl(`${OC_ENDPOINT}/events`));
    stream = source;
    source.addEventListener('open', () => onEvent('open'));
    source.addEventListener('changed', () => onEvent('changed'));
    source.addEventListener('words', event => onEvent('words', event.data));
    source.onerror = () => {
      if (!live()) return;
      onEvent('error');
      // The browser retries a dropped stream itself; a closed one needs a fresh connection.
      if (source.readyState !== EventSource.CLOSED) return;
      stream = null;
      clearTimeout(retryTimer);
      retryTimer = setTimeout(connect, retryDelay);
      retryDelay = Math.min(retryDelay * 2, 15000);
    };
  }
  function onVisibility() { if (!document.hidden && live()) void load(); }

  const view = mountChatView(root, {
    footer: line, logLabel: 'On-call conversation', composerLabel: 'Message On-call', placeholder: 'Message On-call…', maxLength: OC_MAX,
    olderOnScroll: true,
    onSubmit: text => { void submit(text); },
    onDraft: () => { ocKeepDraft(view.getDraft()); },
    onPendingAction: pendingAction,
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
    picker = chatModelPicker.mount({base: OC_ENDPOINT, label: 'On-call',
      read: async path => path.endsWith('/models')
        ? {client: 'claude', current: {}, models: chat.models.map(model => ({id: String(model.id), label: String(model.name || model.id),
          default: model.id === chat.defaultModel, efforts: []}))}
        : {model: shownModel() === chat.defaultModel ? '' : shownModel()},
      write: async (_, body) => {
        chat.model = body.model || chat.defaultModel;
        return {model: chat.model === chat.defaultModel ? '' : chat.model, applied: false};
      }, onError: text => showBanner(text, {error: true})});
    form.insertBefore(picker.el, form.querySelector('.gchat-wave, .gchat-attach, .gchat-mic, .gchat-send'));
  }
  view.setDraft(ocDraft);
  const say = text => showBanner(text, {error: true});
  ocSay = say;
  toggle.onclick = () => { void startOrStop(); };
  mute.onclick = () => call?.setMuted(!callState?.muted);
  document.addEventListener('visibilitychange', onVisibility);
  if (call) {
    // The level changes many times a second; only what the pane shows repaints it.
    let seen = '';
    unsubscribe = call.subscribe(next => {
      callState = next;
      const now = JSON.stringify([next.phase, next.here, next.muted, next.voice, next.problem]);
      if (now !== seen) { seen = now; paint(); }
    });
    unlisten = call.events(onEvent);
  }

  function dispose() {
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
  }
  p.workspaceDispose = dispose;

  paint('bottom');
  void load('bottom');
  if (!call) connect();
}

// Whether the pane's own Mute and Hang up are on screen: laid out, not hidden and not under anything else. In doubt, no.
function ocControlsSeen() {
  const controls = document.querySelectorAll('.oncall-line .oncall-mute, .oncall-line .oncall-toggle');
  return controls.length === 2 && [...controls].every(control => {
    const box = control.getBoundingClientRect();
    return box.width > 0 && box.height > 0 && getComputedStyle(control).visibility !== 'hidden'
      && control.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
  });
}
let ocBarCheck = () => {};     // set by `ocBarWatch`; the pane calls it when it goes away

// The call belongs to the page, not the pane: while one runs in this tab and the pane's controls are not on screen, a bar
// has its state, its time, Mute and Hang up. A Hang up that failed leaves the bar with what went wrong, until it is closed or
// the pane, whose message line says the same, is on screen.
function ocBarWatch(call) {
  let bar = null, timer = null, watch = null, failed = '';
  const time = () => {
    if (failed) return;
    const seconds = Math.max(0, Math.floor((Date.now() - (call.state.startedAt || Date.now())) / 1000));
    bar.querySelector('.oncall-bar-time').textContent = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
  };
  function fill() {
    const word = failed || ocWord(call.state), label = bar.querySelector('.oncall-bar-state');
    if (label.textContent !== word) label.textContent = word;
    bar.classList.toggle('oncall-bar-failed', !!failed);
    bar.querySelector('.oncall-bar-time').hidden = bar.querySelector('[data-oncall="mute"]').hidden = !!failed;
    bar.querySelector('[data-oncall="close"]').hidden = !failed;
    const hangUp = bar.querySelector('[data-oncall="hang-up"]'), action = failed ? 'Try again' : 'Hang up';
    if (hangUp.textContent !== action) hangUp.textContent = action;
    const mute = bar.querySelector('[data-oncall="mute"]'), muted = !!call.state.muted;
    if (mute.getAttribute('aria-pressed') === String(muted)) return;
    mute.textContent = muted ? 'Unmute' : 'Mute';
    mute.setAttribute('aria-pressed', String(muted));
  }
  // Adds or removes the bar, and writes nothing when nothing changes.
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
      else if (action === 'close') { failed = ''; paint(call.state); }
      else if (action === 'hang-up') {
        button.disabled = true;
        void Promise.resolve(call.hangUp()).then(() => { failed = ''; }, error => { failed = ocHangUpFailure(error); ocSay?.(failed); })
          .finally(() => { button.disabled = false; paint(call.state); });
      }
    });
    document.body.append(bar);
    document.body.classList.add('oncall-calling');
    fill();
    time();
    timer = setInterval(time, 1000);
  }
  function paint(state) {
    // The page can move the pane off the screen in many ways, so during a call it is looked at a few times a second.
    if (ocHere(state) && state.phase !== 'ending') failed = '';     // another call began
    if (!ocHere(state) && !failed) { clearInterval(watch); watch = null; }
    else if (!watch) watch = setInterval(place, 250);
    // After every listener has run: at Call the pane is one of them, and it shows its Mute only then.
    queueMicrotask(() => { place(); if (bar) fill(); });
  }
  ocBarCheck = place;
  call.subscribe(paint);
  paint(call.state);
}
if (ocCall()) ocBarWatch(ocCall());
