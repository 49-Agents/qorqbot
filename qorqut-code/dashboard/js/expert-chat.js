// The expert session's own chat, on the left in place of Ordubashy's while the Expert agents tab is open. The tab calls
// window.expertAgentsOpenChat(session) when a row is clicked and window.expertAgentsCloseChat() when it goes away
// (js/expert-agents.js). The swap is the Chat area's takeover, the way a thread does it: the mounted Ordubashy chat keeps
// its node and its state in memory but off-screen, where it sends nothing and acknowledges no read, and coming back is the
// thread path's own return (the main node again, then a fresh read of it). Messages, composer and scrolling are the shared
// view (js/chat-view.js); this file is only the transport of the routes in app/qorqut/expert_agents/HTTP.md.
const XC_ENDPOINT = '/root/expert-agents';
const XC_PAGE = 30;             // the newest page the state route answers
const XC_OLDER = 10;            // one older page per scroll to the top, as the agent chat reads them
const XC_SEEN_DELAY = 400;      // the read mark waits for the render to settle, like the agent chat's
const XC_MAX = 20000;           // the composer's limit; the server checks the text again
const XC_WAIT_MS = 3000;        // a message another client is answering waits for that turn, then goes again

// ---- the chat area the two hooks work on
// The mounted Ordubashy chat's host inside the left column (js/global-chat.js `mountAgentView`): its children are the main
// chat, a thread, or this session's chat. One of them, never two.
function xcChatHost() {
  const pane = document.getElementById('global-agent-chat');
  return pane ? pane.querySelector('.gchat-view-host') : null;
}
// The mounted chat's own view object: the one thing that can hand the area back (js/agent-workspace.js reads it the same way).
function xcActiveView() { return typeof globalAgentViewActive !== 'undefined' ? globalAgentViewActive : null; }
// ---- the top-left button
// The roster menu's button (js/global-agents.js `paintSelection`) draws the selected agent's glyph. While a session's
// chat is shown it draws the lightning instead, at the glyph's own size and colour (the trigger's rules in
// css/agent-workspace.css, `aicon('zap', ...)` in js/core.js); closing the chat puts back exactly what was there.
let xcTriggerHeld = null;
function xcPaintTrigger(shown) {
  const trigger = document.querySelector('[data-agent-nav-trigger]');
  if (!trigger) { xcTriggerHeld = null; return; }
  if (shown) {
    if (typeof aicon !== 'function') return;                 // the page's own helper draws it
    if (xcTriggerHeld?.node === trigger) return;             // already the lightning
    xcTriggerHeld = {node: trigger, html: trigger.innerHTML};
    trigger.innerHTML = aicon('zap', 'currentColor', 28);
  } else if (xcTriggerHeld?.node === trigger) {
    trigger.innerHTML = xcTriggerHeld.html;
    xcTriggerHeld = null;
  }
}

// ---- the routes, the request bodies and the presentation fields (plain, so a test reads them without a page)
function xcSessionBase(sessionId) { return `${XC_ENDPOINT}/sessions/${encodeURIComponent(String(sessionId || ''))}`; }
function xcRoutes(sessionId) {
  const base = xcSessionBase(sessionId);
  return {base, chat: `${base}/chat`, history: `${base}/chat/history`, events: `${base}/chat/events`,
    messages: `${base}/chat/messages`, interrupt: `${base}/chat/interrupt`, attachments: `${base}/chat/attachments`,
    seen: `${base}/seen`};
}
// A send names itself: the same key in the same session is the same message, so a retried request is not sent twice.
function xcMessageBody(text, key) { return {text: String(text ?? ''), idempotency_key: String(key || '')}; }
// The composer's text with what each attachment answered under it, joined as the agent chat joins them.
function xcMessageText(text, references = []) {
  return [String(text ?? ''), ...references].filter(part => String(part ?? '').trim()).join('\n\n');
}
// One transcript entry (HTTP.md) as the shared view's entry: the controller maps exactly these fields.
function xcEntry(entry) {
  const speaker = entry?.speaker === 'user' || entry?.speaker === 'notice' ? entry.speaker : 'agent';
  return {key: String(entry?.key ?? ''), speaker, text: String(entry?.text ?? ''), timestamp: entry?.timestamp ?? null,
    partial: entry?.partial === true, position: entry?.position ?? null};
}
// A send keeps the key it went out with while the owner sends the same text again, so a lost answer cannot become a second
// message; a different text, or other files under it, is a different message and takes a new one.
function xcAttempt(held, text, nextKey, files = []) {
  const chosen = files.map(file => file.key).join(' ');
  if (held && held.text === text && held.files === chosen) return held;
  return {text, files: chosen, key: nextKey(), saved: []};
}
// The newest reply that finished a turn: the one a read mark may cover. Mid-work lines (`partial: true`) and unknown
// ones (`partial: null`) are not replies yet.
function xcNewestReply(entries) {
  let key = '';
  for (const entry of entries || []) if (entry?.speaker === 'agent' && entry?.partial === false) key = entry.key;
  return key;
}
// The reply each session's chat has already marked seen. A reply is marked once, whether it arrived before the chat was
// opened or after, so closing the chat and opening it again does not send the mark a second time; a newer reply is a
// new mark. The screen's dot follows this mark, not the chat being on screen.
const xcSeenReplies = new Map();
function xcSeenReply(sessionId) { return xcSeenReplies.get(String(sessionId || '')) || ''; }
function xcRememberSeen(sessionId, key) { if (key) xcSeenReplies.set(String(sessionId || ''), String(key)); }

// ---- what the composer keeps per session: the unsent draft survives switching sessions, tabs and reloads
// (js/feedback.js draftStore, kept in this browser).
let xcDrafts = null;
function xcDraft() { return xcDrafts ||= draftStore('qorqut.expertChat.draft.'); }
// Messages this page sent that the conversation does not show yet, kept when their chat closes: the box was already
// emptied for them, so the next opening of that session shows them again, still waiting or with their Resend.
const xcUnsent = new Map();          // session id -> pending items
// How many messages of a session still need the owner: the failed ones, and in a chat that is closed also the waiting
// ones, because they go again only while their chat is open.
function xcUnsentCount(sessionId) {
  const id = String(sessionId || '');
  if (xcShown?.id === id && !xcShown.closed()) return xcShown.failed();
  return (xcUnsent.get(id) || []).filter(item => item.state === 'failed' || item.state === 'waiting').length;
}
// The session rows show that count (js/expert-agents.js); they are painted again only when one of them changed.
let xcUnsentTold = '';
function xcTellRows() {
  const counts = [...new Set([...xcUnsent.keys(), xcShown?.id].filter(Boolean))].map(id => [id, xcUnsentCount(id)]).filter(([, count]) => count);
  const now = JSON.stringify(counts);
  if (now === xcUnsentTold) return;
  xcUnsentTold = now;
  window.expertAgentsRepaintRows?.();
}
// ---- a message shown the moment it is sent, until the conversation itself shows it
// How many owner entries already carry this exact text: the sent message is in the conversation once there is one more.
function xcOwnerCount(entries, text) {
  const wanted = String(text ?? '').trim();
  return (entries || []).filter(entry => entry?.speaker === 'user' && String(entry.text ?? '').trim() === wanted).length;
}
const XC_PENDING_LABEL = {sending: 'Sending…', sent: '', failed: 'Not sent', waiting: ''};
function xcPendingItem(item) {
  const failed = item.state === 'failed', waiting = item.state === 'waiting';
  return {key: item.key, speaker: 'user', text: item.shown ?? item.text, state: item.state,
    stateLabel: item.stateLabel || XC_PENDING_LABEL[item.state] || '', resendable: failed,
    actions: failed ? [{key: 'resend', label: 'Resend'}, {key: 'dismiss', label: 'Dismiss'}]
      : waiting ? [{key: 'cancel', label: 'Cancel'}] : []};
}
// The app that is answering the conversation the owner's message would take over: the refusal names it, in the words the
// line above the box uses.
function xcWaitingApp(error) {
  const app = String(error?.details?.app || '');
  if (app === 'terminal') return 'the terminal';
  if (app === 'claude-app') return 'the Claude app';
  return /terminal/i.test(String(error?.serverMessage || '')) ? 'the terminal' : 'the Claude app';
}
function xcWaitingLabel(app) { return 'Waiting for it to finish in ' + app + '…'; }
// The app the chat's own state says is answering the conversation now, in the same words; empty when none is.
function xcSessionApp(session) {
  const held = session?.elsewhere;
  if (!held || !held.busy) return '';
  return held.app === 'terminal' ? 'the terminal' : 'the Claude app';
}
// A sent message leaves the pending list when the conversation shows it, or a minute after it was sent once no turn runs
// (a message the client rewrote is never matched word for word).
function xcPrunePending(pending, entries, working, now = Date.now()) {
  return (pending || []).filter(item => item.state !== 'sent'
    || (xcOwnerCount(entries, item.match ?? item.text) <= item.base && (working || now - item.sentAt < 60000)));
}

// ---- the class's title for the chat's head
// Read once with the route that offers the classes, then kept. Until it answers, or if it refuses, the class is named by
// the id the session's row already carries.
let xcClasses = null;
function xcClassTitles() {
  if (!xcClasses) xcClasses = api(`${XC_ENDPOINT}/classes`)
    .then(answer => new Map((coreData(answer).classes || []).map(item => [String(item.id), String(item.title || item.id)])))
    .catch(() => new Map());
  return xcClasses;
}

// ---- the swap in and out
// Which session's chat the left side shows now, or null. One at a time: another session's chat replaces it.
let xcShown = null;
function expertAgentsOpenChat(session) {
  const id = String(session?.id || '');
  const view = xcActiveView(), host = xcChatHost();
  if (!id || !view || !host) return false;
  if (xcShown?.id === id && xcShown.node.isConnected) return true;    // this session's chat is already there
  // The area can show a thread too: its own leave path goes first, so only one chat is ever visible.
  if (host.querySelector('.gchat-takeover') && view.clearPairedSource?.() === false) return false;
  xcShown?.dispose();
  xcShown = xcChatMount(id, session, host, view);
  xcTellRows();
  xcPaintTrigger(!!xcShown);
  return !!xcShown;
}
function expertAgentsCloseChat() {
  const shown = xcShown;
  if (!shown) return;
  xcShown = null;
  shown.dispose();
  xcTellRows();
  xcPaintTrigger(false);
  // Back exactly as the thread path returns: the main chat's own node in its host, then a fresh read of it.
  if (xcActiveView() === shown.area) shown.area.clearPairedSource?.();
}

// ---- one session's chat
// `area` is the mounted Ordubashy chat whose column this chat takes while it is open.
function xcChatMount(id, session, host, area) {
  const routes = xcRoutes(id);
  const node = document.createElement('div');
  node.className = 'xchat';
  node.dataset.expertChat = id;
  node.innerHTML = `<header class="xchat-head"><span class="xchat-name"></span><span class="xchat-class"></span></header>
    <div class="xchat-feed"></div>`;
  const nameNode = node.querySelector('.xchat-name'), classNode = node.querySelector('.xchat-class'), feed = node.querySelector('.xchat-feed');
  host.replaceChildren(node);

  const chat = {session: {...session, id}, entries: [], byKey: new Map(), older: null, olderLoaded: false,
    working: false, banner: '', loadFailure: '', seen: xcSeenReply(id), loading: false, again: false, olderBusy: false, sending: false,
    stopping: false, attempt: null, files: [], reconnecting: false, dead: false, pending: xcUnsent.get(id) || [], activity: '', restarts: 0};
  xcUnsent.delete(id);
  let stream = null, seenTimer = null, retryTimer = null, retryDelay = 1000, titles = new Map(), waitTimer = null;
  let activityLine = null, activityText = null;   // the status line above the box, made once the composer exists
  let elsewhereLine = null, elsewhereText = null; // the line for a conversation another client holds
  const live = () => !chat.dead && node.isConnected;

  // The head: the name the row reads as (the model may have given it one since the row) and its class's title.
  function paintHead() {
    if (chat.dead) return;
    const name = String(chat.session?.display_name || chat.session?.name || '').trim();
    const classId = String(chat.session?.class || chat.session?.group || '');
    nameNode.textContent = name || 'Untitled';
    nameNode.title = name;
    classNode.textContent = titles.get(classId) || classId;
  }
  function paint(scroll = 'preserve') {
    if (chat.dead) return;
    view.render({
      entries: chat.entries.map(xcEntry),
      pending: chat.pending.map(xcPendingItem),
      composer: {inputDisabled: false, sendDisabled: chat.sending, filesDisabled: chat.sending,
        attachments: chat.files.map(file => ({key: file.key, name: file.file.name})),
        // Stop only ends a turn this host runs; while another app answers the conversation it stops nothing.
        stop: chat.working && !chat.session?.elsewhere?.busy, stopDisabled: chat.stopping,
        stopTitle: chat.stopping ? 'Stopping…' : 'Stop this session',
        placeholder: 'Message…'},
      older: {visible: chat.older != null, disabled: chat.olderBusy},
      banner: {text: chat.banner, role: 'status'},
      empty: {text: chat.entries.length ? '' : 'No messages yet.'},
    }, {scroll});
    paintActivity();
    paintElsewhere();
    checkSeen();
    xcTellRows();
  }
  // While another client holds the conversation, one line above the box says where it is open and that the next message
  // continues it here: the first message sent from Qorqbot takes it over.
  function paintElsewhere() {
    if (!elsewhereLine) return;
    const held = chat.session?.elsewhere;
    elsewhereLine.hidden = !held;
    if (held) elsewhereText.textContent = `Open in ${held.app === 'terminal' ? 'the terminal' : 'the Claude app'}. Your next message continues it here.`;
  }
  // The line above the box while the session works: what it last said it is doing, as Ordubashy's chat shows it.
  function paintActivity() {
    if (!activityLine || !activityText) return;
    activityLine.hidden = !chat.working;
    activityText.textContent = chat.activity || 'Working…';
  }
  function showBanner(text) {
    chat.banner = text || '';
    if (!chat.dead) view.render({banner: {text: chat.banner, role: 'status'}});
  }

  // ---- the conversation: the newest page from the state route, older pages from the history route
  // A state page is the newest page of the conversation: a held entry is updated in place, a new one follows the others.
  function absorb(page) {
    for (const entry of page || []) {
      const held = chat.byKey.get(entry.key);
      if (held) Object.assign(held, entry);
      else { const copy = {...entry}; chat.byKey.set(copy.key, copy); chat.entries.push(copy); }
    }
  }
  // A history page lies above everything held; it is added once per key.
  function absorbOlder(page) {
    const older = (page || []).filter(entry => !chat.byKey.has(entry.key)).map(entry => ({...entry}));
    if (!older.length) return;
    for (const entry of older) chat.byKey.set(entry.key, entry);
    chat.entries = older.concat(chat.entries);
    chat.olderLoaded = true;
  }
  function applyState(data) {
    if (data?.session) chat.session = data.session;
    // More arrived than one page holds (the computer slept): entries between the held ones and this page are missing, so
    // the chat starts again from this page and reads the rest as older pages.
    const page = data?.entries || [];
    if (data?.older != null && page.length && chat.entries.length && !page.some(entry => chat.byKey.has(entry.key))) {
      chat.entries = []; chat.byKey.clear(); chat.olderLoaded = false; chat.restarts += 1;
    }
    chat.working = data?.working === true;
    chat.activity = typeof data?.activity === 'string' ? data.activity : '';
    absorb(page);
    chat.pending = xcPrunePending(chat.pending, chat.entries, chat.working);
    // Once older pages are held, the oldest of them decides where the next one starts, not the newest page.
    if (!chat.olderLoaded) chat.older = data?.older ?? null;
    paintHead();
  }
  // A failed read's banner goes with the next read that works; any other message stays.
  function loadWorked() { if (chat.banner && chat.banner === chat.loadFailure) showBanner(''); }
  async function load(scroll = 'auto') {
    if (chat.dead) return;
    if (chat.loading) { chat.again = true; return; }
    chat.loading = true;
    try {
      const data = coreData(await api(`${routes.chat}?limit=${XC_PAGE}`));
      if (!live()) return;
      applyState(data);
      loadWorked();
      paint(scroll);
    } catch (error) {
      if (live()) showBanner(chat.loadFailure = uiFailure(error, {load: true}));
    } finally {
      chat.loading = false;
      if (chat.again && live()) { chat.again = false; void load(); }
    }
  }
  async function loadOlder() {
    if (chat.dead || chat.olderBusy || chat.older == null) return;
    chat.olderBusy = true;
    const restarts = chat.restarts;
    paint();
    try {
      const data = coreData(await api(`${routes.history}?before=${encodeURIComponent(chat.older)}&limit=${XC_OLDER}`));
      if (!live() || restarts !== chat.restarts) return;
      absorbOlder(data.entries || []);
      chat.older = data.older ?? null;
      loadWorked();
      paint('prepend');
    } catch (error) {
      if (live()) showBanner(chat.loadFailure = uiFailure(error, {load: true}));
    } finally {
      chat.olderBusy = false;
      if (live()) paint();
    }
  }

  // ---- the read mark
  // The agent chat's rule: a finished reply that a render has put on screen counts as read only while the browser tab is
  // visible, no dialog covers the chat, and the view is at its bottom. The reply may have arrived before this chat was
  // opened; a reply that arrives while the owner reads further up stays unread until he comes back down to it. Each
  // reply is marked once, so a chat closed and opened again does not mark it twice.
  function checkSeen() {
    clearTimeout(seenTimer);
    if (chat.dead) return;
    const key = xcNewestReply(chat.entries);
    if (!key || key === chat.seen) return;
    seenTimer = setTimeout(async () => {
      if (!live() || document.hidden || !view.isAtBottom() || key !== xcNewestReply(chat.entries)) return;
      // A dialog over the chat is not the owner reading it.
      if ([...document.querySelectorAll('[aria-modal="true"]')].some(element => element.getClientRects().length && !element.contains(node))) return;
      chat.seen = key;
      let marked = false;
      try { coreData(await post(routes.seen, {})); marked = true; } catch (_) { if (chat.seen === key) chat.seen = ''; }
      if (!marked) return;
      xcRememberSeen(id, key);
      // The screen's rows are read again now, so the dot goes at once instead of at its next poll.
      window.expertAgentsRefreshRows?.();
    }, XC_SEEN_DELAY);
  }

  // ---- sending: the files go to the session's own uploads folder first, then the message, which carries their references
  // The message shows at once in the conversation as "Sending…", and the box is free for the next one. A send that fails
  // stays there as "Not sent" with Resend, which goes again with the same key, the same text and the same files.
  // A conversation another app answers takes one message at a time: messages wait in the order they were sent, the next
  // only once the one before it was sent or cancelled, and a message typed while others wait joins the end.
  const waiting = () => chat.pending.filter(item => item.state === 'waiting');
  const waitingLabel = () => { const app = xcSessionApp(chat.session); return app ? xcWaitingLabel(app) : ''; };
  function armWaiting() {
    if (waitTimer || chat.dead || !live() || !waiting().length) return;
    waitTimer = setTimeout(() => { waitTimer = null; sendNextWaiting(); }, XC_WAIT_MS);
  }
  function sendNextWaiting() {
    if (chat.dead || !live()) return;
    const next = waiting()[0];
    if (!next) return;
    if (chat.sending) { armWaiting(); return; }        // a send is running: the wait continues, nothing is dropped
    void submit(null, next, {quiet: true});
  }
  // A message typed while another one waits goes behind it; its files belong to it, not to the next message.
  function enqueue(typed, files) {
    const attempt = {text: typed, key: newRequestId(), saved: []};
    const shown = [typed.trim(), ...files.map(file => `📎 ${file.file.name}`)].filter(Boolean).join('\n');
    chat.pending = [...chat.pending, {key: attempt.key, attempt, text: typed, shown, files,
      state: 'waiting', stateLabel: waitingLabel()}];
    chat.files = [];
    view.setDraft('');
    xcDraft().clear(id);
    showBanner('');
    paint();
    armWaiting();
  }
  async function submit(text, again = null, {quiet = false} = {}) {
    const typed = again ? again.text : String(text ?? '');
    const files = again ? (again.files || []) : [...chat.files];
    if (chat.dead || (!typed.trim() && !files.length)) return;
    if (!again) {
      if (chat.sending || waiting().length) { enqueue(typed, files); return; }
      chat.attempt = xcAttempt(chat.attempt, typed, newRequestId, files);
    } else if (!quiet && (chat.sending || waiting().some(held => held !== again))) {
      again.state = 'waiting';                          // asked for again, but it waits its turn with the others
      again.stateLabel = waitingLabel();
      again.files = again.files || files;
      paint();
      armWaiting();
      return;
    }
    if (chat.sending) return;
    const attempt = again ? again.attempt : chat.attempt;
    const shown = again ? again.shown : [typed.trim(), ...files.map(file => `📎 ${file.file.name}`)].filter(Boolean).join('\n');
    const item = again || {key: attempt.key, attempt, text: typed, shown, files};
    if (!quiet) Object.assign(item, {state: 'sending', stateLabel: ''});
    if (!chat.pending.includes(item)) chat.pending = [...chat.pending, item];
    // The files belong to this message now: the composer is empty for the next one, and a retry keeps this message's own.
    if (!again) { chat.files = []; view.setDraft(''); xcDraft().clear(id); }
    chat.sending = true;
    showBanner('');
    if (quiet) paint('preserve'); else { paint('auto'); view.scrollToBottom(); }
    let sent = false;
    try {
      const references = [];
      for (const file of files) {
        const saved = attempt.saved.find(entry => entry.key === file.key);
        if (saved) { references.push(saved.reference); continue; }
        const answer = coreData(await api(routes.attachments, {method: 'POST', headers: {
          'Content-Type': 'application/octet-stream', 'X-File-Name': encodeURIComponent(file.file.name),
          'Idempotency-Key': file.key}, body: file.file}));
        attempt.saved.push({key: file.key, reference: answer.reference});
        references.push(answer.reference);
      }
      const message = xcMessageText(typed, references);
      // Counted before the send: the conversation holds the message once it has one more owner entry with this text.
      Object.assign(item, {match: message, base: xcOwnerCount(chat.entries, message)});
      const data = coreData(await post(routes.messages, xcMessageBody(message, attempt.key)));
      // Confirmed: what comes next is a new message, with a key of its own.
      if (chat.attempt === attempt) chat.attempt = null;
      sent = true;
      Object.assign(item, {state: 'sent', stateLabel: '', sentAt: Date.now()});
      if (live()) applyState(data);
    } catch (error) {
      // Another client is answering the conversation: the message keeps its place and its words, and goes again by
      // itself, with the same key. Any other failure leaves the send where it was: Resend sends it again with that key.
      if (String(error?.code || '') === 'busy_elsewhere') waitForTurn(item, error);
      else {
        item.state = 'failed';
        item.stateLabel = '';
        if (live()) showBanner(uiFailure(error));
      }
    } finally {
      chat.sending = false;
      // A retry never scrolls the view or flashes "Sending…" every few seconds: it keeps the waiting label until it goes.
      if (live()) paint(quiet ? 'preserve' : (sent ? 'auto' : 'preserve'));
      if (sent) {
        clearTimeout(waitTimer);
        waitTimer = null;
        sendNextWaiting();                            // the next waiting message may go at once
      } else if (waiting().length) armWaiting();
      // The session was opened again while this send ran: the chat shown now holds the message and shows how it ended.
      if (chat.dead && xcShown?.id === id) xcShown.refresh();
      xcTellRows();
    }
  }
  // A message held for another client's turn keeps its place in the queue and goes again while this chat is open.
  function waitForTurn(item, error) {
    item.state = 'waiting';
    item.stateLabel = xcWaitingLabel(xcWaitingApp(error));
    if (!live()) return;
    paint();
    armWaiting();
  }
  function pendingAction(action, key) {
    const item = chat.pending.find(held => held.key === key);
    if (!item) return;
    if (item.state === 'waiting' && action === 'cancel') {
      clearTimeout(waitTimer);
      waitTimer = null;
      chat.pending = chat.pending.filter(held => held !== item);
      if (live()) paint();
      armWaiting();
      return;
    }
    if (item.state !== 'failed') return;
    if (action === 'resend') void submit(null, item);
    else if (action === 'dismiss') { chat.pending = chat.pending.filter(held => held !== item); paint(); }
  }
  async function stop() {
    if (chat.dead || chat.stopping) return;
    chat.stopping = true;
    paint();
    try {
      const data = coreData(await post(routes.interrupt, {}));
      chat.working = data?.working === true;
      if (live()) void load();
    } catch (error) {
      if (live()) showBanner(uiFailure(error));
    } finally {
      chat.stopping = false;
      if (live()) paint();
    }
  }
  function addFiles(files) {
    if (chat.dead || chat.sending) return;
    const chosen = [...(files || [])].filter(file => file && file.name);
    if (!chosen.length) return;
    if (chat.files.length + chosen.length > 10 || chosen.some(file => file.size > 25 * 1024 * 1024)) {
      showBanner('Choose up to 10 files, each 25 MB or smaller.');
      return;
    }
    chat.files = [...chat.files, ...chosen.map(file => ({key: newRequestId(), file}))];
    showBanner('');
    paint();
  }
  function removeFile(key) {
    if (chat.dead || chat.sending) return;
    chat.files = chat.files.filter(item => item.key !== key);
    paint();
  }

  // ---- the stream: it says only that something moved, and the page reads the state again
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
    const source = new EventSource(evUrl(routes.events));
    stream = source;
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
      // The browser retries a dropped stream itself; a closed one needs a fresh connection.
      if (source.readyState === EventSource.CLOSED) { stream = null; retry(connect); }
    };
  }
  function onVisibility() { if (!document.hidden && live()) { void load(); checkSeen(); } }

  const view = mountChatView(feed, {
    logLabel: 'Conversation with this session', composerLabel: 'Message this session', placeholder: 'Message…', maxLength: XC_MAX,
    olderOnScroll: true,
    onSubmit: text => { void submit(text); },
    onDraft: () => xcDraft().save(id, view.getDraft()),
    onPendingAction: (action, key) => pendingAction(action, key),
    onOlder: () => { void loadOlder(); },
    onStop: () => { void stop(); },
    onFiles: files => addFiles(files),
    onAttachmentRemove: key => removeFile(key),
    onViewportChange: () => checkSeen(),
    // A file link opens in the work-folder pane beside the chat (js/expert-agents.js); anything else, or no pane, a new tab.
    onFilePreview: ({href}) => { if (!window.expertAgentsShowFile?.(href)) window.open(href, '_blank', 'noopener'); },
  });
  // The model and effort pill sits at the bottom left of this composer too, mounted the way the agent chat mounts its own
  // (js/chat-model-picker.js). Its base is this session's chat route: the session's client is fixed at creation, so only its
  // model and effort change, and a value set reaches an open session from the next message (`applied`).
  const label = String(session?.display_name || session?.name || '').trim() || 'this session';
  const form = view?.elements?.composer;
  const picker = form && typeof chatModelPicker !== 'undefined'
    ? chatModelPicker.mount({base: routes.chat, label, read: async path => coreData(await api(path)),
      write: async (path, body) => coreData(await post(path, body)), onError: showBanner})
    : null;
  if (picker) form.insertBefore(picker.el, form.querySelector('.gchat-wave, .gchat-attach, .gchat-mic, .gchat-send'));
  // The status line sits right above the box, drawn with the agent chat's own activity line (css/managed-chat.css, its dots css/global-chat.css).
  if (form) {
    activityLine = document.createElement('div');
    activityText = document.createElement('span');
    activityLine.className = 'mchat-activity xchat-activity';
    activityLine.setAttribute('role', 'status'); activityLine.setAttribute('aria-live', 'polite');
    activityLine.hidden = true;
    activityLine.innerHTML = '<span class="mchat-dots" aria-hidden="true"><i></i><i></i><i></i></span>';
    activityText.className = 'mchat-activity-text';
    activityLine.append(activityText);
    form.before(activityLine);
    elsewhereLine = document.createElement('div');
    elsewhereText = document.createElement('span');
    elsewhereLine.className = 'xchat-elsewhere';
    elsewhereLine.setAttribute('role', 'status');
    elsewhereLine.hidden = true;
    elsewhereLine.append(elsewhereText);
    form.before(elsewhereLine);
  }
  view.setDraft(xcDraft().read(id));
  document.addEventListener('visibilitychange', onVisibility);

  function dispose() {
    if (chat.dead) return;
    chat.dead = true;
    if (chat.pending.length) xcUnsent.set(id, chat.pending);
    closeStream();
    clearTimeout(seenTimer); clearTimeout(retryTimer); clearTimeout(waitTimer);
    document.removeEventListener('visibilitychange', onVisibility);
    picker?.dispose();
    activityLine?.remove();
    elsewhereLine?.remove();
    view.dispose();
    node.remove();
  }

  paintHead();
  void xcClassTitles().then(map => { titles = map; paintHead(); });
  paint('bottom');
  void load('bottom');
  connect();
  armWaiting();
  return {id, node, area, dispose, closed: () => chat.dead, failed: () => chat.pending.filter(item => item.state === 'failed').length,
    refresh: () => { paint(); armWaiting(); void load(); }};
}

window.expertAgentsUnsent = xcUnsentCount;
window.expertAgentsOpenChat = expertAgentsOpenChat;
window.expertAgentsCloseChat = expertAgentsCloseChat;