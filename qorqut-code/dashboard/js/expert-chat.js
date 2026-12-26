// One expert session's chat, in the main chat's place while the Expert agents tab is open (the takeover a thread uses).
// Routes: app/qorqut/expert_agents/HTTP.md. Nothing may touch the document or storage at load.
const XC_ENDPOINT = '/root/expert-agents';

function xcRoutes(sessionId) {
  const base = `${XC_ENDPOINT}/sessions/${encodeURIComponent(String(sessionId || ''))}`, chat = `${base}/chat`;
  return {base, chat, history: `${chat}/history`, events: `${chat}/events`, messages: `${chat}/messages`,
    interrupt: `${chat}/interrupt`, attachments: `${chat}/attachments`, seen: `${base}/seen`};
}
function xcMessageBody(text, key) { return {text: String(text ?? ''), idempotency_key: String(key || '')}; }
function xcMessageText(text, references = []) {
  return [String(text ?? ''), ...references].filter(part => String(part ?? '').trim()).join('\n\n');
}
function xcEntry(entry) {
  const speaker = ['user', 'notice'].includes(entry?.speaker) ? entry.speaker : 'agent';
  return {key: String(entry?.key ?? ''), speaker, text: String(entry?.text ?? ''), timestamp: entry?.timestamp ?? null,
    partial: entry?.partial === true, position: entry?.position ?? null};
}
// the same text and files again are the same message: its key is kept, so a lost answer cannot send it twice
function xcAttempt(held, text, nextKey, files = []) {
  const chosen = files.map(file => file.key).join(' ');
  return held && held.text === text && held.files === chosen ? held : {text, files: chosen, key: nextKey(), saved: []};
}
// `partial: true` (mid-work) and `null` are not finished replies
function xcNewestReply(entries) {
  const reply = (entries || []).findLast(entry => entry?.speaker === 'agent' && entry?.partial === false);
  return reply ? reply.key : '';
}
const xcSeenReplies = new Map(); // session id -> key of the reply already marked seen
function xcSeenReply(sessionId) { return xcSeenReplies.get(String(sessionId || '')) || ''; }
function xcRememberSeen(sessionId, key) { if (key) xcSeenReplies.set(String(sessionId || ''), String(key)); }

let xcDrafts = null;
function xcDraft() { return xcDrafts ||= draftStore('qorqut.expertChat.draft.'); }
const xcUnsent = new Map(); // session id -> pending items kept while its chat is closed
// messages that need the owner; in a closed chat the waiting ones too, since they go again only while it is open
function xcUnsentCount(sessionId) {
  const id = String(sessionId || '');
  if (xcShown?.id === id && !xcShown.closed()) return xcShown.failed();
  return (xcUnsent.get(id) || []).filter(item => item.state === 'failed' || item.state === 'waiting').length;
}
let xcUnsentTold = '';
function xcTellRows() {
  const counts = JSON.stringify([...new Set([...xcUnsent.keys(), xcShown?.id].filter(Boolean))]
    .map(id => [id, xcUnsentCount(id)]).filter(([, count]) => count));
  if (counts === xcUnsentTold) return;
  xcUnsentTold = counts;
  window.expertAgentsRepaintRows?.();
}
function xcOwnerCount(entries, text) {
  const wanted = String(text ?? '').trim();
  return (entries || []).filter(entry => entry?.speaker === 'user' && String(entry.text ?? '').trim() === wanted).length;
}
function xcPendingItem(item) {
  const failed = item.state === 'failed';
  return {key: item.key, speaker: 'user', text: item.shown ?? item.text, state: item.state,
    stateLabel: item.stateLabel || (failed ? 'Not sent' : item.state === 'sending' ? 'Sending…' : ''), resendable: failed,
    actions: failed ? [{key: 'resend', label: 'Resend'}, {key: 'dismiss', label: 'Dismiss'}]
      : item.state === 'waiting' ? [{key: 'cancel', label: 'Cancel'}] : []};
}
// the app a `busy_elsewhere` refusal names
function xcWaitingApp(error) {
  const app = String(error?.details?.app || '');
  const terminal = app === 'terminal' || (app !== 'claude-app' && /terminal/i.test(String(error?.serverMessage || '')));
  return terminal ? 'the terminal' : 'the Claude app';
}
function xcWaitingLabel(app) { return `Waiting for it to finish in ${app}…`; }
// '' when no other app is answering now
function xcSessionApp(session) {
  const held = session?.elsewhere;
  return !held?.busy ? '' : held.app === 'terminal' ? 'the terminal' : 'the Claude app';
}
// a sent message stays until the conversation shows it, or a minute once no turn runs (a rewritten one never matches)
function xcPrunePending(pending, entries, working, now = Date.now()) {
  return (pending || []).filter(item => item.state !== 'sent'
    || (xcOwnerCount(entries, item.match ?? item.text) <= item.base && (working || now - item.sentAt < 60000)));
}

let xcClasses = null; // promise of class id -> title, read once
let xcShown = null; // the one session chat on screen
function expertAgentsOpenChat(session) {
  const id = String(session?.id || '');
  const area = typeof globalAgentViewActive !== 'undefined' ? globalAgentViewActive : null;
  const host = document.getElementById('global-agent-chat')?.querySelector('.gchat-view-host');
  if (!id || !area || !host) return false;
  if (xcShown?.id === id && xcShown.node.isConnected) return true;
  if (host.querySelector('.gchat-takeover') && area.clearPairedSource?.() === false) return false; // a thread leaves first
  xcShown?.dispose();
  xcShown = xcChatMount(id, session, host, area);
  xcTellRows();
  return !!xcShown;
}
function expertAgentsCloseChat() {
  const shown = xcShown;
  if (!shown) return;
  xcShown = null;
  shown.dispose();
  xcTellRows();
  if (typeof globalAgentViewActive !== 'undefined' && globalAgentViewActive === shown.area) shown.area.clearPairedSource?.();
}

// `area` is the mounted main chat view whose column this takes.
function xcChatMount(id, session, host, area) {
  const routes = xcRoutes(id);
  const node = document.createElement('div');
  node.className = 'xchat';
  node.dataset.expertChat = id;
  node.innerHTML = `<header class="xchat-head"><span class="xchat-name"></span><span class="xchat-class"></span></header>
    <div class="xchat-feed"></div>`;
  const nameNode = node.querySelector('.xchat-name'), classNode = node.querySelector('.xchat-class'), feed = node.querySelector('.xchat-feed');
  host.replaceChildren(node);

  let info = {...session, id}, entries = [], older = null, olderLoaded = false, restarts = 0, working = false, activity = '';
  let banner = '', loadFailure = '', seen = xcSeenReply(id), loading = false, again = false, olderBusy = false;
  let sending = false, stopping = false, attempt = null, files = [], dead = false;
  let pending = xcUnsent.get(id) || [], titles = new Map();
  let stream = null, seenTimer = null, retryTimer = null, retryDelay = 1000, waitTimer = null;
  const chat = {reconnecting: false}; // an object because connect() is also cut from this file and run alone
  let activityLine = null, activityText = null, elsewhereLine = null, elsewhereText = null;
  const byKey = new Map();
  xcUnsent.delete(id);
  const live = () => !dead && node.isConnected;

  function paintHead() {
    if (dead) return;
    const name = String(info.display_name || info.name || '').trim(), classId = String(info.class || info.group || '');
    nameNode.textContent = name || 'Untitled';
    nameNode.title = name;
    classNode.textContent = titles.get(classId) || classId;
  }
  function paint(scroll = 'preserve') {
    if (dead) return;
    const elsewhere = info.elsewhere;
    view.render({
      entries: entries.map(xcEntry),
      pending: pending.map(xcPendingItem),
      composer: {inputDisabled: false, sendDisabled: sending, filesDisabled: sending,
        attachments: files.map(file => ({key: file.key, name: file.file.name})),
        // Stop ends only a turn this host runs
        stop: working && !elsewhere?.busy, stopDisabled: stopping,
        stopTitle: stopping ? 'Stopping…' : 'Stop this session', placeholder: 'Message…'},
      older: {visible: older != null, disabled: olderBusy},
      banner: {text: banner, role: 'status'},
      empty: {text: entries.length ? '' : 'No messages yet.'},
    }, {scroll});
    if (activityLine) {
      activityLine.hidden = !working;
      activityText.textContent = activity || 'Working…';
    }
    if (elsewhereLine) {
      elsewhereLine.hidden = !elsewhere;
      if (elsewhere) elsewhereText.textContent = `Open in ${elsewhere.app === 'terminal' ? 'the terminal' : 'the Claude app'}. Your next message continues it here.`;
    }
    checkSeen();
    xcTellRows();
  }
  function showBanner(text) {
    banner = text || '';
    if (!dead) view.render({banner: {text: banner, role: 'status'}});
  }

  function applyState(data) {
    if (data?.session) info = data.session;
    const page = data?.entries || [];
    // a gap (the computer slept): start again from this page and read the rest as older pages
    if (data?.older != null && page.length && entries.length && !page.some(entry => byKey.has(entry.key))) {
      entries = [];
      byKey.clear();
      olderLoaded = false;
      restarts++;
    }
    working = data?.working === true;
    activity = typeof data?.activity === 'string' ? data.activity : '';
    for (const entry of page) {
      const held = byKey.get(entry.key);
      if (held) Object.assign(held, entry);
      else {
        const copy = {...entry};
        byKey.set(copy.key, copy);
        entries.push(copy);
      }
    }
    pending = xcPrunePending(pending, entries, working);
    if (!olderLoaded) older = data?.older ?? null; // once older pages are held, theirs says where the next starts
    paintHead();
  }
  function loadWorked() { if (banner && banner === loadFailure) showBanner(''); }
  function loadFailed(error) { if (live()) showBanner(loadFailure = uiFailure(error, {load: true})); }
  async function load(scroll = 'auto') {
    if (dead) return;
    if (loading) { again = true; return; }
    loading = true;
    try {
      const data = coreData(await api(`${routes.chat}?limit=30`));
      if (!live()) return;
      applyState(data);
      loadWorked();
      paint(scroll);
    } catch (error) {
      loadFailed(error);
    } finally {
      loading = false;
      if (again && live()) { again = false; void load(); }
    }
  }
  async function loadOlder() {
    if (dead || olderBusy || older == null) return;
    olderBusy = true;
    const mine = restarts;
    paint();
    try {
      const data = coreData(await api(`${routes.history}?before=${encodeURIComponent(older)}&limit=10`));
      if (!live() || mine !== restarts) return;
      const page = (data.entries || []).filter(entry => !byKey.has(entry.key)).map(entry => ({...entry}));
      for (const entry of page) byKey.set(entry.key, entry);
      if (page.length) {
        entries = page.concat(entries);
        olderLoaded = true;
      }
      older = data.older ?? null;
      loadWorked();
      paint('prepend');
    } catch (error) {
      loadFailed(error);
    } finally {
      olderBusy = false;
      if (live()) paint();
    }
  }

  // a reply is read once it is on screen: visible tab, no dialog over the chat, view at the bottom
  function checkSeen() {
    clearTimeout(seenTimer);
    const key = !dead && xcNewestReply(entries);
    if (!key || key === seen) return;
    seenTimer = setTimeout(async () => {
      if (!live() || document.hidden || !view.isAtBottom() || key !== xcNewestReply(entries)) return;
      if ([...document.querySelectorAll('[aria-modal="true"]')].some(el => el.getClientRects().length && !el.contains(node))) return;
      seen = key;
      try {
        coreData(await post(routes.seen, {}));
      } catch {
        if (seen === key) seen = '';
        return;
      }
      xcRememberSeen(id, key);
      window.expertAgentsRefreshRows?.();
    }, 400);
  }

  // While another app answers the conversation, messages wait and go one by one in the order sent.
  const waiting = () => pending.filter(item => item.state === 'waiting');
  const waitingLabel = () => { const app = xcSessionApp(info); return app ? xcWaitingLabel(app) : ''; };
  const withFiles = (text, chosen) => [text.trim(), ...chosen.map(file => `📎 ${file.file.name}`)].filter(Boolean).join('\n');
  function armWaiting() {
    if (waitTimer || !live() || !waiting().length) return;
    waitTimer = setTimeout(() => { waitTimer = null; sendNextWaiting(); }, 3000);
  }
  function sendNextWaiting() {
    const next = live() && waiting()[0];
    if (!next) return;
    if (sending) armWaiting();
    else void submit(null, next, true);
  }
  function clearComposer() {
    view.setDraft('');
    xcDraft().clear(id);
  }
  function enqueue(text) {
    const key = newRequestId();
    pending = [...pending, {key, attempt: {text, key, saved: []}, text, shown: withFiles(text, files), files,
      state: 'waiting', stateLabel: waitingLabel()}];
    files = [];
    clearComposer();
    showBanner('');
    paint();
    armWaiting();
  }
  // `item`: a pending message going again. `quiet`: its own retry, which keeps the waiting label and the scroll.
  async function submit(text, item = null, quiet = false) {
    const typed = item ? item.text : String(text ?? '');
    const chosen = item ? item.files || [] : [...files];
    if (dead || (!typed.trim() && !chosen.length)) return;
    if (!item) {
      if (sending || waiting().length) return enqueue(typed);
      attempt = xcAttempt(attempt, typed, newRequestId, chosen);
    } else if (!quiet && (sending || waiting().some(other => other !== item))) {
      Object.assign(item, {state: 'waiting', stateLabel: waitingLabel(), files: chosen});
      paint();
      armWaiting();
      return;
    }
    if (sending) return;
    const request = item ? item.attempt : attempt;
    const message = item || {key: request.key, attempt: request, text: typed, shown: withFiles(typed, chosen), files: chosen};
    if (!quiet) Object.assign(message, {state: 'sending', stateLabel: ''});
    if (!pending.includes(message)) pending = [...pending, message];
    if (!item) {
      files = [];
      clearComposer();
    }
    sending = true;
    showBanner('');
    if (quiet) paint();
    else { paint('auto'); view.scrollToBottom(); }
    let sent = false;
    try {
      const references = [];
      for (const file of chosen) {
        let saved = request.saved.find(entry => entry.key === file.key);
        if (!saved) {
          const answer = coreData(await api(routes.attachments, {method: 'POST', headers: {'Content-Type': 'application/octet-stream',
            'X-File-Name': encodeURIComponent(file.file.name), 'Idempotency-Key': file.key}, body: file.file}));
          request.saved.push(saved = {key: file.key, reference: answer.reference});
        }
        references.push(saved.reference);
      }
      const body = xcMessageText(typed, references);
      // counted before the send: it has arrived once one more owner entry holds this text
      Object.assign(message, {match: body, base: xcOwnerCount(entries, body)});
      const data = coreData(await post(routes.messages, xcMessageBody(body, request.key)));
      if (attempt === request) attempt = null;
      sent = true;
      Object.assign(message, {state: 'sent', stateLabel: '', sentAt: Date.now()});
      if (live()) applyState(data);
    } catch (error) {
      // busy elsewhere: it keeps its place and goes again by itself under the same key
      if (String(error?.code || '') === 'busy_elsewhere') {
        Object.assign(message, {state: 'waiting', stateLabel: xcWaitingLabel(xcWaitingApp(error))});
        if (live()) { paint(); armWaiting(); }
      } else {
        Object.assign(message, {state: 'failed', stateLabel: ''});
        if (live()) showBanner(uiFailure(error));
      }
    } finally {
      sending = false;
      if (live()) paint(sent && !quiet ? 'auto' : 'preserve');
      if (sent) {
        clearTimeout(waitTimer);
        waitTimer = null;
        sendNextWaiting();
      } else if (waiting().length) armWaiting();
      if (dead && xcShown?.id === id) xcShown.refresh(); // reopened meanwhile: that chat shows how it ended
      xcTellRows();
    }
  }
  function pendingAction(action, key) {
    const item = pending.find(other => other.key === key);
    const drop = () => { pending = pending.filter(other => other !== item); };
    if (item?.state === 'waiting' && action === 'cancel') {
      clearTimeout(waitTimer);
      waitTimer = null;
      drop();
      if (live()) paint();
      armWaiting();
    } else if (item?.state === 'failed') {
      if (action === 'resend') void submit(null, item);
      else if (action === 'dismiss') { drop(); paint(); }
    }
  }
  async function stop() {
    if (dead || stopping) return;
    stopping = true;
    paint();
    try {
      const data = coreData(await post(routes.interrupt, {}));
      working = data?.working === true;
      if (live()) void load();
    } catch (error) {
      if (live()) showBanner(uiFailure(error));
    } finally {
      stopping = false;
      if (live()) paint();
    }
  }
  function addFiles(list) {
    const added = [...(list || [])].filter(file => file && file.name);
    if (dead || sending || !added.length) return;
    if (files.length + added.length > 10 || added.some(file => file.size > 25 * 1024 * 1024)) {
      return showBanner('Choose up to 10 files, each 25 MB or smaller.');
    }
    files = [...files, ...added.map(file => ({key: newRequestId(), file}))];
    showBanner('');
    paint();
  }

  function closeStream() { if (stream) { stream.close(); stream = null; } }
  function retry(action) {
    clearTimeout(retryTimer);
    if (!live()) return;
    retryTimer = setTimeout(() => { if (live()) void action(); }, retryDelay);
    retryDelay = Math.min(retryDelay * 2, 15000);
  }
  function connect() {
    closeStream();
    if (!live()) return;
    const source = stream = new EventSource(evUrl(routes.events));
    source.addEventListener('open', () => {
      retryDelay = 1000;
      if (!chat.reconnecting) return;
      chat.reconnecting = false;
      showBanner('');
      void load();
    });
    source.addEventListener('changed', () => { if (live()) void load(); });
    source.addEventListener('done', () => { closeStream(); showBanner('This chat is no longer available.'); });
    source.onerror = () => {
      if (!live()) return;
      chat.reconnecting = true;
      showBanner('Reconnecting…');
      // the browser retries a dropped stream itself; a closed one needs a new connection
      if (source.readyState === EventSource.CLOSED) { stream = null; retry(connect); }
    };
  }
  function onVisibility() { if (!document.hidden && live()) { void load(); checkSeen(); } }

  const view = mountChatView(feed, {
    logLabel: 'Conversation with this session', composerLabel: 'Message this session', placeholder: 'Message…', maxLength: 20000,
    olderOnScroll: true,
    onSubmit: text => { void submit(text); },
    onDraft: () => xcDraft().save(id, view.getDraft()),
    onPendingAction: pendingAction,
    onOlder: () => { void loadOlder(); },
    onStop: () => { void stop(); },
    onFiles: addFiles,
    onAttachmentRemove: key => {
      if (dead || sending) return;
      files = files.filter(file => file.key !== key);
      paint();
    },
    onViewportChange: () => checkSeen(),
    onFilePreview: ({href}) => { if (!window.expertAgentsShowFile?.(href)) window.open(href, '_blank', 'noopener'); },
  });
  // the model and effort pill, on this session's route: its client is fixed, so only those two change
  const label = String(session?.display_name || session?.name || '').trim() || 'this session';
  const form = view?.elements?.composer;
  const picker = form && typeof chatModelPicker !== 'undefined' ? chatModelPicker.mount({base: routes.chat, label,
    read: async path => coreData(await api(path)), write: async (path, body) => coreData(await post(path, body)), onError: showBanner}) : null;
  if (picker) form.insertBefore(picker.el, form.querySelector('.gchat-wave, .gchat-attach, .gchat-mic, .gchat-send'));
  if (form) {
    // a status line right above the box, its text in a span
    const statusLine = (className, html = '') => {
      const line = document.createElement('div'), text = document.createElement('span');
      line.className = className;
      line.setAttribute('role', 'status');
      line.hidden = true;
      line.innerHTML = html;
      line.append(text);
      form.before(line);
      return [line, text];
    };
    [activityLine, activityText] = statusLine('mchat-activity xchat-activity', '<span class="mchat-dots" aria-hidden="true"><i></i><i></i><i></i></span>');
    activityLine.setAttribute('aria-live', 'polite');
    activityText.className = 'mchat-activity-text';
    [elsewhereLine, elsewhereText] = statusLine('xchat-elsewhere');
  }
  view.setDraft(xcDraft().read(id));
  document.addEventListener('visibilitychange', onVisibility);

  function dispose() {
    if (dead) return;
    dead = true;
    if (pending.length) xcUnsent.set(id, pending);
    closeStream();
    clearTimeout(seenTimer);
    clearTimeout(retryTimer);
    clearTimeout(waitTimer);
    document.removeEventListener('visibilitychange', onVisibility);
    picker?.dispose();
    activityLine?.remove();
    elsewhereLine?.remove();
    view.dispose();
    node.remove();
  }

  paintHead();
  xcClasses ||= api(`${XC_ENDPOINT}/classes`)
    .then(answer => new Map((coreData(answer).classes || []).map(item => [String(item.id), String(item.title || item.id)])))
    .catch(() => new Map());
  void xcClasses.then(map => { titles = map; paintHead(); });
  paint('bottom');
  void load('bottom');
  connect();
  armWaiting();
  return {id, node, area, dispose, closed: () => dead, failed: () => pending.filter(item => item.state === 'failed').length,
    refresh: () => { paint(); armWaiting(); void load(); }};
}

window.expertAgentsUnsent = xcUnsentCount;
window.expertAgentsOpenChat = expertAgentsOpenChat;
window.expertAgentsCloseChat = expertAgentsCloseChat;
