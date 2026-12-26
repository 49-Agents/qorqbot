// Opening or reading a chat never starts, stops or types into an agent; only a sent message wakes it. Some tools cut this file
// between marker texts and run each piece alone, so keep the marker lines and give no piece a new outer name.
// A Map whose values also outlive a reload where js/feedback.js `draftStore` exists. `write` gives the stored text ('' stores nothing).
function globalChatKept(name, write = value => value, read = text => text) {
  const memory = new Map();
  if (typeof draftStore !== 'function') return memory;
  const store = draftStore(`qorqut.draft.chat.${name}.`);
  const get = key => {
    if (!memory.has(key)) {
      const kept = store.read(key);
      if (!kept) return undefined;
      try {
        const value = read(kept);
        if (value !== undefined) memory.set(key, value);
      } catch {}
    }
    return memory.get(key);
  };
  return {
    get,
    has: key => get(key) !== undefined,
    set(key, value) { memory.set(key, value); store.save(key, write(value)); },
    delete(key) { memory.delete(key); store.clear(key); },
  };
}
const GLOBAL_CHAT_DRAFTS = globalChatKept('text'); // scope -> unsent composer text
const GLOBAL_CHAT_FILES = new Map(); // scope -> [{key, file, saved?, savedPin?}]
const GLOBAL_CHAT_COMPOSER = globalChatKept('scope'); // agent id -> scope its draft and files were last bound to
// scope -> {text, fileKey, files, key, pin}: frozen identity of an unconfirmed send; `files` do not survive a reload
const GLOBAL_CHAT_SENDS = globalChatKept('send', ({files, ...send}) => JSON.stringify(send), text => ({...JSON.parse(text), files: []}));
const GLOBAL_CHAT_INFLIGHT = new Map(); // scope -> {text, promise, opening?}
const GLOBAL_CHAT_RESENDS = new Map(); // input id or `held:<id>` -> {key, pin, position, pending}
const GLOBAL_CHAT_OPENING = new Map(); // agent id -> {text, probe, at, position, key, sent, promise}
const GLOBAL_CHAT_HIDDEN = new Set(); // inputs the owner dismissed or resent
const GLOBAL_CHAT_HELD = new Map(); // `<agent>\n<request key>` -> {text, createdAt}, until its transcript echo
// ms: a just opened session writes the owner's line slightly before the input record is stamped
const GLOBAL_CHAT_ECHO_SLACK = 2000;
const GLOBAL_CHAT_ACCEPTED = new Map(); // scope -> {records, consumed}: accepted messages not yet in the transcript; display only
const globalChatText = text => String(text ?? '').replace(/\r\n/g, '\n').trimEnd();
async function globalChatOpenFocusReference(ref, context = {}) {
  const pane = Object.hasOwn(context, 'pane') ? context.pane : typeof _agpad !== 'undefined' ? _agpad : null;
  const agentId = String(context.agentId ?? pane?.agentId ?? '');
  const current = () => context.isCurrent?.() !== false && (typeof _agpad === 'undefined' || _agpad === pane)
    && (!pane || (pane.open && (!agentId || String(pane.agentId ?? '') === agentId)));
  if (!current()) return false;
  const identified = typeof ref?.id === 'string' && !!ref.id;
  if (identified && ref.type === 'task') return agentOpenRecordReference(ref);
  // Ordubashy's global chat shows these beside itself, in Focus
  if (identified && ['table', 'reference', 'signoff', 'project'].includes(ref.type) && pane?.open && pane.workspaceRole === 'ordubashy'
    && pane.agentId && state.scope === 'global' && state.globalTab === 'agents') {
    const paired = async open => { const opened = await open(ref); return current() && opened === true; };
    if (pane.view !== 'focus') {
      await agpadSetView(pane, 'focus');
      if (!current() || pane.view !== 'focus') return false;
    }
    if (pane.surface) {
      await agpadSurfaceClose(pane);
      if (!current() || pane.surface || pane.view !== 'focus') return false;
    }
    const frame = pane.workspaceFrame;
    const framed = () => !!(frame?.isConnected && pane.el?.contains(frame));
    if (framed()) {
      await frame.workspaceReady;
      if (!current() || pane.workspaceFrame !== frame || !framed()) return false;
      const child = frame.contentWindow, open = child?.agentWorkspacePairedReference;
      if (typeof open === 'function' && child.document.querySelector('.agfocus')) return paired(open);
    }
    const open = pane.focusMount?.isConnected && window.agentWorkspacePairedReference;
    return typeof open === 'function' ? paired(open) : false;
  }
  return taskProgressOpenReference(ref?.project_slug ?? null, ref, current);
}
function globalChatAccept(scope, text, input, position, command = false) {
  if (!scope || !input?.id) return;
  const accepted = GLOBAL_CHAT_ACCEPTED.get(scope) || {records: [], consumed: new Set()};
  GLOBAL_CHAT_ACCEPTED.set(scope, accepted);
  let record = accepted.records.find(item => item.id === input.id);
  if (!record) accepted.records.push(record = {id: input.id, entry: null});
  Object.assign(record, {text, position, command, state: input.state, sequence: input.sequence ?? Number.MAX_SAFE_INTEGER,
    idempotencyKey: input.idempotency_key, createdAt: Date.parse(input.created_at)});
}
const globalChatKey = target => target?.conversation_id ? `${target.provider || ''}\n${target.conversation_id}` : null;
const globalChatScope = (agentId, target) => globalChatKey(target) ? `${agentId}\n${globalChatKey(target)}` : null;
const globalChatQuery = target => target ? `&conversation=${encodeURIComponent(target.conversation_id)}&provider=${encodeURIComponent(target.provider || '')}` : '';
function globalChatReadable(agentId) {
  const root = document.querySelector(`[data-global-chat="${CSS.escape(agentId)}"]`);
  if (document.hidden || !root?.isConnected || root.closest('[inert],[hidden],[aria-hidden="true"]')) return false;
  if ([...document.querySelectorAll('[aria-modal="true"]')].some(el => el.getClientRects().length && !el.contains(root))) return false;
  if (!root.getClientRects().length || getComputedStyle(root).visibility === 'hidden') return false;
  const scroll = root.querySelector('.gchat-scroll');
  return !!scroll && scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 48;
}
const GLOBAL_CHAT_PAGE = 30;
const GLOBAL_CHAT_OLDER = 10;
const GLOBAL_CHAT_LINK_WAIT = 60_000;
const GLOBAL_CHAT_LOADED_MAX = 100;
const GLOBAL_CHAT_LOADED_KEEP = 50;
let globalChatPaired = null; // the record thread the Chat area shows; js/record-workspace.js follows it
function globalChatPairedSource() { return globalChatPaired; }
function globalChatPairedNotify(source) {
  globalChatPaired = source ? {type: source.type, id: source.id, project_id: source.project_id ?? null} : null;
  window.dispatchEvent(new CustomEvent('global-chat-paired', {detail: globalChatPaired}));
}
const GLOBAL_CHAT_MAX = 17000;
// these stored no input; any other failure leaves the outcome unknown and keeps the send's identity
const GLOBAL_CHAT_REFUSALS = new Set(('capture_disabled capture_not_ready binding_not_ready operation_unavailable unsupported_runtime '
  + 'terminal_changed validation_error not_found forbidden idempotency_conflict managed_command session_closed driver_unavailable '
  + 'cli_unavailable cli_not_signed_in resume_failed resume_unavailable open_timeout open_busy session_opening host_unverified '
  + 'terminal_offline terminal_required terminal_present terminal_mode_off runtime_switching session_command compaction_off compaction_running').split(' '));
const GLOBAL_CHAT_REFUSAL_TEXT = {
  capture_disabled: 'Chat unavailable.',
  capture_not_ready: 'Connecting. Try again in a moment.',
  binding_not_ready: 'Connecting. Try again in a moment.',
  terminal_changed: 'Not delivered. Check the agent and try again.',
  managed_command: 'This command isn’t available when Qorqbot runs the agent.',
  session_command: 'Use /compact or /clear from the composer; it isn’t sent to the agent.',
  compaction_off: 'Shortening conversations is turned off on this installation.',
  compaction_running: 'This conversation is being shortened. Try again when that finishes.',
  session_closed: 'Not running. Send the message again to start it.',
  driver_unavailable: 'Couldn’t start. Check in Settings that Claude Code or Codex is connected, then send again.',
};
const GLOBAL_CHAT_INPUT_LABEL = {inbox_nudge: 'Inbox nudge', bootstrap_recovery: 'Session recovery', context_compacted: 'Context compacted',
  conversation_cleared: 'Conversation cleared', telegram: 'Telegram', broadcast: 'Broadcast', direct_message: 'Direct message'};
const GLOBAL_CHAT_INPUT_STATE = {waiting: 'Waiting', submitting: 'Sending…', uncertain: 'Delivery unconfirmed', submitted: 'Sent',
  failed: 'Not delivered', undelivered: 'Not delivered'};
// The expanded text of these is machine-made, so only a marker shows. context_compacted and conversation_cleared are Chat's own.
const globalChatMarkerOnly = type => ['inbox_nudge', 'bootstrap_recovery', 'context_compacted', 'conversation_cleared'].includes(type);
const globalChatNoticeLabel = system => system && !system.verified ? 'Unverified notice' : GLOBAL_CHAT_INPUT_LABEL[system?.input_type] || 'System notice';
const globalChatBase = id => `/root/agents/${encodeURIComponent(id)}/chat`;
const globalChatHasContext = agent => (agent.role?.id || agent.role_id) === 'ordubashy';
let globalAgentViewActive = null;
const PAIRED_THREAD_BUSY = 'Wait for the message to send, or save the signoff, before leaving this thread.';
function agentViewDispose() { globalAgentViewActive?.dispose(); }
function mountAgentView(pane, agent, opts = {}) {
  agentViewDispose();
  if (typeof agentTerminalView !== 'undefined' && agentTerminalView.on()) {
    return agentTerminalView.mountView(pane, agent, opts, {mountChat: mountGlobalChat, openReference: globalChatOpenFocusReference,
      adopt: view => { globalAgentViewActive = view; }, release: view => { if (globalAgentViewActive === view) globalAgentViewActive = null; }});
  }
  let chat = null, disposed = false;
  const chatHost = document.createElement('div');
  chatHost.className = 'gchat-view-host';
  pane.replaceChildren(chatHost);
  const current = () => !disposed && (!opts.isCurrent || opts.isCurrent());
  const showChat = () => {
    if (!current()) return;
    chatHost.hidden = false;
    if (chat) return;
    const agentId = String(agent.agent_id ?? '');
    chat = mountGlobalChat(chatHost, agent, {openReference: ref => globalChatOpenFocusReference(ref, {agentId, isCurrent: () => current() && !chatHost.hidden})});
  };
  const openInChat = open => {
    if (!current()) return false;
    showChat();
    return open() ?? false;
  };
  const watcher = setInterval(() => { if (!chatHost.isConnected || !current()) view.dispose(); }, 2000);
  const view = {
    showChat,
    selectPairedSource(source, generation, onUnavailable, onReference, onBack) {
      if (disposed || !opts.isCurrent?.()) return false;
      if (chatHost.hidden) showChat();
      if (!chat || chatHost.hidden) return false;
      return chat.selectPairedSource?.(source, generation, onUnavailable, onReference, onBack) ?? false;
    },
    clearPairedSource: generation => chat?.clearPairedSource?.(generation) ?? false,
    pairedCanLeave: () => chat?.pairedCanLeave?.() ?? true,
    openSession: item => openInChat(() => chat?.openSession(item)),
    showMainChat: () => openInChat(() => chat?.showMainChat()),
    dispose() {
      if (disposed) return;
      disposed = true;
      clearInterval(watcher);
      chat?.dispose();
      chat = null;
      chatHost.remove();
      if (globalAgentViewActive === view) globalAgentViewActive = null;
    },
  };
  globalAgentViewActive = view;
  showChat();
  return view;
}
// options: {openReference, openTerminal, onExecution, readOnly, watcher}
function mountGlobalChat(pane, agent, options = {}) {
  const agentId = agent.agent_id, base = globalChatBase(agentId), label = agent.display_name || agent.name || 'Agent';
  const readOnly = options.readOnly === true || (agent.role?.id || agent.role_id) === 'session';
  const watcherView = options.watcher === true; // a new conversation every run; the owner's one control is "Turn on"
  const entries = new Map();
  // view-only conversations above this one, oldest first: {conversation, entries, older, since?}; `since`: link not heard yet
  const earlier = [];
  let session = null, conversation = null, inputs = [], held = [], older = null, shown, clears = 0, shownInputs = [];
  let cursor = 0, lastRead = 0, composerScope = null, hasLocal = false;
  let stream = null, retryTimer = null, retryDelay = 1000, readTimer = null, streamDown = false, parked = false, parkTimer = null;
  let disposed = false, loading = false, again = false, generation = 0, finished = false, reading = 0;
  let bannerText = '', reconnecting = false, olderBusy = false, view = null, clearAttempt = null, contextStatus = null;
  let pairedHost = null, pairedConversation = null, pairedGeneration = 0, turnOnBar = null, turnOnReads = 0;
  let takeover = null; // {node, dead, chat?}: what stands in this chat's place
  let managedBar = null, conversationMenu = null;
  const cleanups = [], reads = new AbortController(), terminalSync = {};
  const hasContext = globalChatHasContext(agent);
  const controls = options.openTerminal && typeof agentTerminalView !== 'undefined' ? `<div class="gchat-session-switch">${agentTerminalView.toggleHtml()}</div>` : '';
  pane.innerHTML = `<div class="gchat" data-global-chat="${esc(agentId)}">${controls}</div>`;
  const root = pane.firstElementChild;
  const sessionLine = document.createElement('div');
  sessionLine.className = 'gchat-session';
  sessionLine.setAttribute('role', 'status');
  sessionLine.setAttribute('aria-live', 'polite');
  sessionLine.dataset.state = 'loading';
  sessionLine.innerHTML = `<span class="gchat-working-tag" role="img" aria-label="${esc(label)} is working" hidden><span class="gchat-working-dots" aria-hidden="true"><i></i><i></i><i></i></span></span><span class="gchat-session-text">Loading…</span>`;
  const sessionText = sessionLine.querySelector('.gchat-session-text');
  const workingTag = sessionLine.querySelector('.gchat-working-tag');
  const live = () => !disposed && (root.isConnected || !!pairedHost?.isConnected || !!takeover?.node?.isConnected);
  const contextVisible = () => live() && root.isConnected && !root.closest('[hidden]') && !finished && !pairedHost && !takeover;
  const originPane = typeof _agpad !== 'undefined' ? _agpad : null;
  const openReference = typeof options.openReference === 'function' ? options.openReference
    : ref => globalChatOpenFocusReference(ref, {pane: originPane, agentId, isCurrent: live});
  const listen = (target, type, handler) => { target.addEventListener(type, handler); cleanups.push(() => target.removeEventListener(type, handler)); };

  // the newest completed reply rendered here; received events never count as read
  function renderedBoundary() {
    let newest = 0;
    for (const key of view.getVisibleKeys()) {
      const entry = entries.get(key);
      if (entry?.speaker === 'agent' && entry.completion_sequence > newest) newest = entry.completion_sequence;
    }
    return newest;
  }
  function scheduleRead() {
    if (readOnly) return;
    clearTimeout(readTimer);
    readTimer = setTimeout(async () => {
      if (!live() || pairedHost || !session || !globalChatReadable(agentId) || !view.isAtBottom()) return;
      const sequence = renderedBoundary();
      if (sequence <= lastRead || sequence <= reading) return;
      reading = sequence;
      const epoch = generation;
      try {
        const result = coreData(await post(`${base}/read`, {sequence}));
        if (epoch !== generation) return;
        lastRead = Math.max(lastRead, result.last_read_sequence || 0);
        if (typeof replyNotifications !== 'undefined') void replyNotifications.refresh();
      } catch {} // the next render or scroll tries again
      finally { if (epoch === generation) reading = 0; }
    }, 400);
  }
  listen(document, 'visibilitychange', () => { if (!document.hidden) scheduleRead(); });
  const visibilityObserver = new MutationObserver(scheduleRead);
  visibilityObserver.observe(document.body, {attributes: true, childList: true, subtree: true, attributeFilter: ['inert', 'hidden', 'aria-hidden']});
  cleanups.push(() => visibilityObserver.disconnect());

  const presentEntry = entry => {
    const {speaker, system} = entry, verified = !!system?.verified;
    const row = (speaker, text, partial) => ({key: entry.id, speaker, text, timestamp: entry.timestamp, partial, position: entry.position});
    if (speaker === 'user' && /^\[Request interrupted by user(?: for tool use)?\]$/.test(String(entry.text ?? '').trim())) {
      return {...row('notice', 'Stopped.', false), typedReferences: [], collapsedSource: null, notice: {label: '', inputType: null, markerOnly: false}};
    }
    const telegram = (speaker === 'user' && /^(?:\[telegram\](?:\s|$)|Qorqut owner (?:message|reply) via Telegram\b)/i.test((entry.text || '').trimStart()))
      || (verified && system.input_type === 'telegram');
    return {...row(speaker, entry.text, entry.partial === true),
      typedReferences: Array.isArray(entry.references)
        ? entry.references.map(ref => readOnly && ['browser', 'tab', 'signoff', 'delta'].includes(ref.type) ? {...ref, available: false} : ref) : [],
      collapsedSource: telegram ? 'telegram' : null,
      ...(speaker === 'notice' ? {notice: {label: globalChatNoticeLabel(system), verified, inputType: system?.input_type || null,
        markerOnly: verified && globalChatMarkerOnly(system.input_type)}} : {})};
  };
  const isAgentMessage = entry => entry.speaker === 'notice' && Array.isArray(entry.agent_message?.recipients);
  const isNudge = entry => entry.speaker === 'notice' && entry.system?.verified === true && entry.system.input_type === 'inbox_nudge';
  // agent text written mid-turn; read from the raw entry, since presentEntry folds `partial: null` into false
  const isMidWork = entry => entry?.speaker === 'agent' && entry.partial !== false && entry.completion_sequence == null && !Array.isArray(entry.references);
  const shownInChat = entry => (typeof testingModeEnabled === 'function' && testingModeEnabled()) || (!isNudge(entry) && !isMidWork(entry));
  function midWorkNote() {
    let newest = null;
    for (const entry of entries.values()) if (!newest || entry.position >= newest.position) newest = entry;
    if (!isMidWork(newest)) return null;
    const plain = String(newest.text ?? '')
      .replace(/```[^\n]*\n?/g, ' ').replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1').replace(/\[([^\]]*)\]\([^)]*\)/g, '$1')
      .replace(/^\s{0,3}(?:#{1,6}|>|[-*+]|\d+[.)])\s+/gm, '').replace(/\*\*|__|~~|`/g, '')
      .replace(/(^|[\s(])[*_](?=\S)/g, '$1').replace(/(\S)[*_](?=[\s).,:;!?]|$)/g, '$1')
      .replace(/\s+/g, ' ').trim();
    return plain ? {text: plain.length > 300 ? `${plain.slice(0, 299)}…` : plain, title: plain} : null;
  }
  // runs of nudges and agent messages collapse into one Activity row; undrawn entries never split a run
  function groupActivity(sorted) {
    const rows = [];
    for (const entry of sorted.filter(shownInChat)) {
      if (!isNudge(entry) && !isAgentMessage(entry)) rows.push(entry);
      else if (rows.at(-1)?.group) rows.at(-1).group.push(entry);
      else rows.push({group: [entry]});
    }
    return rows.map(row => {
      if (!row.group) return presentEntry(row);
      const seen = new Set(), recipients = [];
      for (const raw of row.group.filter(isAgentMessage).flatMap(entry => entry.agent_message.recipients)) {
        const name = String(raw?.display_name || 'Agent'), id = String(raw?.agent_id || ''), key = id || `name:${name}`;
        if (seen.has(key)) continue;
        seen.add(key);
        recipients.push({id, name, glyphHtml: agentGlyph({...raw?.presentation, agent_id: raw?.agent_id, display_name: raw?.display_name, role: raw?.role}, 16)});
      }
      return {...presentEntry(row.group[0]), text: '', notice: {label: 'Activity', verified: true, markerOnly: true,
        activity: {nudgeCount: row.group.filter(isNudge).length, recipients}}};
    });
  }
  const compactionMarker = ({conversation, older}) => conversation?.continues && older == null ? [{id: `compacted:${globalChatKey(conversation)}`,
    speaker: 'notice', text: '', timestamp: conversation.continues.at,
    system: {verified: true, input_type: conversation.continues.reason === 'clear' ? 'conversation_cleared' : 'context_compacted'}}] : [];
  // positions compare only inside one conversation
  const orderedEntries = (parts = [{entries}]) => groupActivity(parts.flatMap(part =>
    [...compactionMarker(part), ...[...part.entries.values()].sort((a, b) => a.position - b.position)]));
  const newestPosition = () => Math.max(-1, ...[...entries.values()].map(entry => entry.position));
  const viewedKey = () => globalChatKey(conversation);
  const loadedParts = () => [...earlier, {conversation, entries, older}];
  const olderAbove = () => { const top = loadedParts()[0]; return top.older != null || !!top.conversation?.continues; };
  // The live session's binding; sending needs it to be the conversation on screen.
  const liveBinding = () => session?.binding || null;
  const viewingLive = () => !!liveBinding() && globalChatKey(liveBinding()) === viewedKey();

  function inputVisible(item, noticeIds) {
    // inbox delivery is backend bookkeeping; only the transcript's own notice marks it
    if (item.origin === 'system' && item.input_type === 'inbox_nudge') return false;
    if (item.state === 'submitted' || GLOBAL_CHAT_HIDDEN.has(item.id) || noticeIds.has(item.id) || supersededOwnerCopy(item)) return false;
    return !!viewedKey() && globalChatKey(item.binding) === viewedKey();
  }
  const globalChatSame = text => globalChatText(text).replace(/\s+/g, ' ').trim();
  // a failed copy goes once its text arrived later or a newer owner message was delivered
  function supersededOwnerCopy(item) {
    if (!ownerChat(item) || !['uncertain', 'failed', 'undelivered'].includes(item.state)) return false;
    const key = globalChatKey(item.binding), since = Date.parse(item.created_at);
    if (inputs.some(other => ownerChat(other) && other.state === 'submitted' && other.sequence > item.sequence && globalChatKey(other.binding) === key)) return true;
    if (!item.body) return false;
    const want = globalChatSame(item.body);
    return [...entries.values()].some(entry => entry.speaker === 'user' && globalChatSame(entry.text) === want && !(Date.parse(entry.timestamp) < since));
  }
  const ownerChat = item => item.origin === 'owner' && item.input_type === 'chat';
  // the view's `pending` rows; also sets shownInputs and hasLocal
  function presentInputs() {
    held.forEach(rememberHeld);
    inputs.forEach(seedHeldAccepted);
    // a verified notice entry already is its input's receipt
    const noticeIds = new Set([...entries.values()].map(entry => entry.system?.input_id).filter(Boolean));
    shownInputs = inputs.filter(item => inputVisible(item, noticeIds)).sort((a, b) => a.sequence - b.sequence);
    const delivered = new Set(shownInputs.map(item => item.idempotency_key).filter(Boolean));
    const receipts = presentReceipts();
    const heldRows = held.filter(item => ['held', 'undelivered'].includes(item.state) && !GLOBAL_CHAT_HIDDEN.has(`held:${item.id}`)
      && !inputs.some(input => input.idempotency_key && input.idempotency_key === item.idempotency_key))
      .sort((a, b) => a.sequence - b.sequence)
      .map(item => ({sequence: item.sequence, createdAt: Date.parse(item.created_at), isHeld: true, model: presentHeld(item)}));
    const visibleIds = new Set([...shownInputs.map(item => item.id), ...heldRows.map(row => row.model.heldId)]);
    const local = [...acceptedBubbles(visibleIds), ...openingBubble(delivered)];
    hasLocal = local.length > 0;
    const keys = new Set([...delivered, ...heldRows.map(row => row.model.idempotencyKey).filter(Boolean)]);
    const trailing = [...heldRows, ...local.filter(row => !keys.has(row.model.idempotencyKey))].sort((a, b) => {
      const timed = !(a.isHeld && b.isHeld) && Number.isFinite(a.createdAt) && Number.isFinite(b.createdAt) && a.createdAt - b.createdAt;
      return timed || (!a.isHeld - !b.isHeld) || a.sequence - b.sequence;
    });
    return [...receipts, ...trailing.map(row => row.model)];
  }
  function heldKey(idempotencyKey) { return `${agentId}\n${idempotencyKey}`; }
  function rememberHeld(item) {
    if (!item?.idempotency_key) return;
    const key = heldKey(item.idempotency_key);
    if (item.state === 'undelivered') GLOBAL_CHAT_HELD.delete(key);
    else GLOBAL_CHAT_HELD.set(key, {text: item.body || '', createdAt: Date.parse(item.created_at)});
  }
  function seedHeldAccepted(item) {
    if (!item?.id || !item.idempotency_key) return;
    const key = heldKey(item.idempotency_key), kept = GLOBAL_CHAT_HELD.get(key), scope = globalChatScope(agentId, item.binding);
    if (!kept || !scope) return;
    const accepted = GLOBAL_CHAT_ACCEPTED.get(scope) || {records: [], consumed: new Set()};
    GLOBAL_CHAT_ACCEPTED.set(scope, accepted);
    let record = accepted.records.find(row => row.id === item.id || row.heldKey === key);
    if (!record) accepted.records.push(record = {id: item.id, entry: null});
    Object.assign(record, {id: item.id, heldKey: key, idempotencyKey: item.idempotency_key, text: kept.text, position: -1, command: false,
      state: item.state, sequence: item.sequence ?? Number.MAX_SAFE_INTEGER,
      createdAt: Number.isFinite(kept.createdAt) ? kept.createdAt : Date.parse(item.created_at)});
  }
  function presentHeld(item) {
    const undelivered = item.state === 'undelivered', key = `held:${item.id}`;
    const pending = GLOBAL_CHAT_RESENDS.get(key)?.pending === true;
    return {key, heldId: item.id, idempotencyKey: item.idempotency_key, speaker: 'user', state: item.state,
      stateLabel: undelivered ? 'Not delivered' : 'Waiting for compaction', inputType: 'chat', resendable: undelivered, text: item.body || '',
      actions: undelivered ? [{key: 'resend', label: 'Resend', disabled: !canSend() || pending, ...(pending ? {title: 'Sending again…'} : {})},
        {key: 'dismiss', label: 'Dismiss'}] : []};
  }
  // each record claims, in send order, the first free user entry newer than what was there when it was sent
  function acceptedBubbles(visibleIds) {
    const accepted = heldAccepted();
    if (!accepted) return [];
    const users = [...entries.values()].filter(entry => entry.speaker === 'user').sort((a, b) => a.position - b.position);
    accepted.records = accepted.records.filter(record => {
      const item = inputs.find(row => row.id === record.id);
      if (item) record.state = item.state;
      const echo = users.find(entry => !accepted.consumed.has(entry.id) && entry.position > record.position
        && globalChatText(entry.text) === globalChatText(record.text) && !(Date.parse(entry.timestamp) < record.createdAt - GLOBAL_CHAT_ECHO_SLACK));
      if (echo) {
        accepted.consumed.add(echo.id);
        record.entry = echo.id;
        if (record.heldKey) GLOBAL_CHAT_HELD.delete(record.heldKey);
      } else if (record.command && record.state === 'submitted') record.entry = 'command'; // a slash command may record no entry
      return !record.entry;
    });
    return accepted.records.filter(record => !GLOBAL_CHAT_HIDDEN.has(record.id) && !visibleIds.has(record.id))
      .map(record => ({sequence: record.sequence, createdAt: record.createdAt, model: {key: record.id, idempotencyKey: record.idempotencyKey,
        speaker: 'user', state: record.state, stateLabel: GLOBAL_CHAT_INPUT_STATE[record.state], inputType: 'chat', resendable: false,
        collapsedSource: null, text: record.text, actions: []}}));
  }
  // what opened a closed session was accepted under `<agent>\nmanaged`; it moves to the conversation that came up
  function heldAccepted() {
    const scope = globalChatScope(agentId, conversation), openedScope = `${agentId}\nmanaged`;
    const early = GLOBAL_CHAT_ACCEPTED.get(openedScope);
    if (!scope) return conversation ? null : early || null;
    if (early && viewingLive()) {
      const accepted = GLOBAL_CHAT_ACCEPTED.get(scope) || {records: [], consumed: new Set()};
      accepted.records.unshift(...early.records.filter(record => !accepted.records.some(item => item.id === record.id)));
      GLOBAL_CHAT_ACCEPTED.set(scope, accepted);
      GLOBAL_CHAT_ACCEPTED.delete(openedScope);
    }
    return GLOBAL_CHAT_ACCEPTED.get(scope) || null;
  }
  // shown until the delivered input or the transcript entry stands for the opening message
  function openingBubble(delivered) {
    const opened = GLOBAL_CHAT_OPENING.get(agentId);
    if (!opened || delivered?.has(opened.key)) return [];
    const want = globalChatText(opened.probe);
    if (want && [...entries.values()].some(entry => entry.speaker === 'user' && entry.position > opened.position
      && globalChatText(entry.text).startsWith(want) && !(Date.parse(entry.timestamp) < opened.at - 2000))) return [];
    return [{sequence: Number.MAX_SAFE_INTEGER, createdAt: opened.at, model: {key: `opening-${agentId}`, speaker: 'user', state: 'submitting',
      stateLabel: GLOBAL_CHAT_INPUT_STATE.submitting, inputType: 'chat', resendable: false, collapsedSource: null, text: opened.text, actions: []}}];
  }
  function presentReceipts() {
    return shownInputs.map(item => {
      const system = item.origin === 'system', kind = GLOBAL_CHAT_INPUT_LABEL[item.input_type] || (system ? 'System notice' : '');
      const resendable = ownerChat(item) && ['failed', 'undelivered'].includes(item.state) && !!item.body && viewingLive();
      const pending = GLOBAL_CHAT_RESENDS.get(item.id)?.pending === true;
      return {key: item.id, idempotencyKey: item.idempotency_key, speaker: system ? 'notice' : 'user', state: item.state,
        stateLabel: GLOBAL_CHAT_INPUT_STATE[item.state], inputType: item.input_type, resendable,
        collapsedSource: item.input_type === 'telegram' ? 'telegram' : null,
        text: globalChatMarkerOnly(item.input_type) ? '' : item.body ?? (item.input_type === 'telegram' ? 'Private message' : ''),
        ...(kind ? {notice: {label: kind}} : {}),
        actions: [
          ...(resendable ? [{key: 'resend', label: 'Resend', disabled: !session?.can_send || pending,
            title: pending ? 'Sending again…' : `${label} isn’t available right now.`}] : []),
          ...(['uncertain', 'failed', 'undelivered'].includes(item.state) ? [{key: 'dismiss', label: 'Dismiss'}] : []),
        ]};
    });
  }

  // ---- session status
  // a closed managed agent is sendable (the message opens it), a stopped terminal agent is not
  const canSend = () => !readOnly && !pairedHost && (session?.compaction != null || (!!session?.can_send
    && (viewingLive() || (!(typeof agentTerminalView !== 'undefined' && agentTerminalView.isTerminal(session)) && agentRuntime.canOpen(session))))) && !finished;
  const selectedFiles = () => GLOBAL_CHAT_FILES.get(composerScope) || [];
  const hasHistory = () => hasShown(entries) || earlier.some(part => hasShown(part.entries)) || shownInputs.length > 0
    || held.some(item => !GLOBAL_CHAT_HIDDEN.has(`held:${item.id}`)) || hasLocal;
  const hasShown = map => [...map.values()].some(shownInChat);
  const sessionSummary = () => {
    if (!session) return {key: 'loading', line: ''};
    if (typeof agentTerminalView !== 'undefined' && agentTerminalView.isTerminal(session)) return agentTerminalView.summary(session, label, viewingLive());
    return agentRuntime.summary(session, label, viewingLive(), {history: hasHistory(),
      opening: agentRuntime.closed(session) && (GLOBAL_CHAT_INFLIGHT.has(composerScope) || GLOBAL_CHAT_OPENING.has(agentId))});
  };
  // ---- slash commands
  const commandCatalogs = new Map(); // provider -> command list, null while loading
  let slashMenu = null;
  function commandCatalog() {
    if (!session) return null;
    const provider = session.provider || 'claude';
    if (!commandCatalogs.has(provider)) {
      commandCatalogs.set(provider, null);
      api(`${base}/commands?client=${encodeURIComponent(provider)}`).then(data => {
        if (disposed) return;
        const list = coreData(data).commands || [];
        // a terminal agent's menu commands are finished in its Terminal, so they are offered
        commandCatalogs.set(provider, typeof agentTerminalView !== 'undefined' && agentTerminalView.isTerminal(session) ? agentTerminalView.catalog(list) : list);
        slashMenu?.refresh();
      }).catch(() => commandCatalogs.delete(provider));
    }
    return commandCatalogs.get(provider);
  }
  function emptyState() {
    const plain = text => ({text, action: null});
    if (hasHistory() || !session) return plain('');
    if (readOnly) return plain('No messages yet.');
    const {key} = sessionSummary();
    if (typeof agentTerminalView !== 'undefined' && agentTerminalView.isTerminal(session)) return agentTerminalView.emptyState(session, label, key, options.openTerminal);
    if (key === 'live' || key === 'working') return plain('Your agent conversation appears here.');
    if (['closed', 'off', 'offline'].includes(key)) return plain(agentRuntime.emptyText(session, label));
    return plain(key === 'starting' ? `Starting ${label}…` : key === 'disabled' ? 'Chat unavailable.' : '');
  }
  // ---- managed runtime
  const runtimeSend = async (path, body) => coreData(await post(`${base}${path}`, body));
  function syncManaged(note = null) {
    if (readOnly) return;
    const terminal = typeof agentTerminalView !== 'undefined' && agentTerminalView.isTerminal(session);
    if (session && !terminal && !managedBar && sessionLine.parentNode) {
      const failed = text => showBanner(text, {error: true});
      // Stop lives in the composer, so the bar has none
      managedBar = agentRuntime.createBar({label, send: runtimeSend, binding: () => liveBinding()?.binding_id || null,
        onChange: () => { paintSession(); void load(); }, onError: failed, stopHere: false,
        clients: typeof agentClients !== 'undefined' ? agentClients : null,
        useOther: async client => coreData(await post(`${base}/use-other-product`, {client}))});
      sessionLine.parentNode.insertBefore(managedBar.el, sessionLine);
      cleanups.push(() => managedBar?.dispose());
      const form = view?.elements?.composer;
      const place = control => {
        form.insertBefore(control.el, form.querySelector('.gchat-wave, .gchat-attach, .gchat-mic, .gchat-send'));
        cleanups.push(() => control.dispose());
      };
      if (form && typeof chatModelPicker !== 'undefined') {
        place(chatModelPicker.mount({base, label, read: async path => coreData(await api(path)),
          write: async (path, body) => coreData(await post(path, body)), onError: failed}));
      }
      if (form && typeof chatConversationMenu !== 'undefined') {
        conversationMenu = chatConversationMenu.mount({label, compact: runCompact, clear: runClear,
          onError: problem => failed(refusalText(problem)), input: view?.elements?.input});
        place(conversationMenu);
      }
    }
    if (managedBar) contextStatus?.hostActivity(managedBar.line);
    managedBar?.update(session, {note});
    conversationMenu?.update(session);
    const showUsage = !terminal && !finished && viewingLive() && session?.managed?.open;
    contextStatus?.paintActivity(showUsage ? session.managed.usage : null);
  }
  // The session line says what the empty conversation's own hint leaves out.
  const sessionLineText = (summary, hint) => hint.text && ['closed', 'off', 'starting'].includes(summary.key) ? '' : summary.line;
  // One repaint
  function paint(patch = {}, scroll = 'preserve') {
    if (disposed) return;
    const summary = sessionSummary(), working = summary.key === 'working' && !streamDown && !finished;
    const terminal = typeof agentTerminalView !== 'undefined' && agentTerminalView.isTerminal(session);
    sessionLine.dataset.state = streamDown && summary.key === 'working' ? 'live' : summary.key;
    sessionLine.classList.toggle('gchat-session-working', working);
    const hint = emptyState();
    sessionText.textContent = finished ? 'This chat is no longer available.'
      : terminal ? agentTerminalView.sessionLineText(summary, hint) : sessionLineText(summary, hint);
    workingTag.hidden = !working || !!agentRuntime.activity(session).text; // the activity line has its own dots
    contextStatus?.show();
    // read before the cards take room from the list, so a reader at its end stays there
    const pinned = !!view?.isAtBottom?.();
    syncManaged(working && viewingLive() ? midWorkNote() : null);
    if (options.openTerminal && typeof agentTerminalView !== 'undefined') agentTerminalView.syncChat(root, session, options, terminalSync);
    sessionLine.hidden = readOnly || (!sessionText.textContent && (workingTag.hidden || workingTag.parentElement !== sessionLine));
    const enabled = canSend(), sending = session?.compaction == null && (opening.busy(composerScope) || opening.holds());
    // while a message opens the session, every control that is off says "Starting <agent>…"
    const starting = !terminal && agentRuntime.closed(session) && (GLOBAL_CHAT_OPENING.has(agentId) || GLOBAL_CHAT_INFLIGHT.has(composerScope));
    const unavailable = () => {
      const why = {finished, paired: !!pairedHost};
      return terminal ? agentTerminalView.unavailableText(session, label, why) : agentRuntime.unavailableText(session, label, {...why, opening: starting});
    };
    const pending = readOnly ? [] : presentInputs();
    view.render({
      ...patch, pending,
      composer: {hidden: readOnly, inputDisabled: !enabled, sendDisabled: !enabled || sending, filesDisabled: !enabled || sending,
        stop: !readOnly && !terminal && !finished && !pairedHost && viewingLive() && agentRuntime.activity(session).stop,
        stopDisabled: !!managedBar?.stopping, stopTitle: managedBar?.stopping ? 'Stopping…' : `Stop what ${label} is doing`,
        disabledReason: enabled ? '' : unavailable(),
        sendingReason: starting ? `Starting ${label}…` : 'Sending your message…',
        filesReason: starting ? `Starting ${label}…` : 'Wait until your message is sent.',
        attachments: selectedFiles().map(file => ({key: file.key, name: file.file.name})),
        placeholder: enabled || !session ? agentRuntime.placeholder(session, label, hasHistory()) : unavailable()},
      older: {visible: olderAbove(), disabled: olderBusy},
      empty: emptyState(), // not `hint`: presentInputs may have changed what counts as history
    }, {scroll});
    if (pinned && !view.isAtBottom()) view.scrollToBottom();
    if (!readOnly && session?.provider) commandCatalog();
  }
  const paintEntries = scroll => paint({entries: orderedEntries(loadedParts())}, scroll);
  const paintInputs = () => paint();
  const paintSession = paintInputs;
  const showBanner = (text, {error = false, brief = false, actions = []} = {}) => {
    bannerText = text || '';
    reconnecting = false;
    view.render({banner: {text: bannerText, role: error ? 'alert' : 'status', brief, actions}});
  };
  function clearSessionCommandDraft(scope, text) {
    if (GLOBAL_CHAT_DRAFTS.get(scope) === text) GLOBAL_CHAT_DRAFTS.delete(scope);
    if (composerScope && GLOBAL_CHAT_DRAFTS.get(composerScope) === text) GLOBAL_CHAT_DRAFTS.delete(composerScope);
    if (live() && view.getDraft() === text) view.setDraft('');
  }
  async function runCompact(note) {
    const binding = liveBinding()?.binding_id, words = String(note ?? '').trim();
    const result = coreData(await post(`${base}/compact`, {...(binding ? {expected_binding: binding} : {}), ...(words ? {note: words} : {})}));
    const message = result.waits_for_session ? `${label} shortens this conversation when it wakes.`
      : result.started === false ? 'This conversation is already being shortened.' : `${label} is writing a summary and carries on from it.`;
    await load();
    if (live()) showBanner(message, {brief: true});
    return true;
  }
  async function runClear() {
    const attempt = clearAttempt ||= {key: newRequestId(), pin: liveBinding()?.binding_id ?? null};
    try {
      const result = coreData(await post(`${base}/clear`, {idempotency_key: attempt.key, ...(attempt.pin ? {expected_binding: attempt.pin} : {})}));
      if (clearAttempt === attempt) clearAttempt = null;
      await load();
      if (live()) showBanner('Conversation cleared.', {brief: true});
      return result;
    } catch (problem) {
      if (GLOBAL_CHAT_REFUSALS.has(problem?.code) && !agentRuntime.isRetryable(problem?.code)) clearAttempt = null;
      throw problem;
    }
  }
  if (options.openTerminal) listen(root, 'click', event => { if (event.target.closest('[data-terminal]')) options.openTerminal(); });

  // Drops the page so nothing stale is read, sent or acknowledged; the draft stays and follows the next conversation.
  function invalidatePage() {
    saveDraft();
    composerScope = null;
    reading = 0;
    clearTimeout(readTimer);
    session = conversation = older = null;
    inputs = [];
    held = [];
    shown = undefined;
    clears++;
    entries.clear();
    earlier.length = 0;
    paint({entries: []});
  }
  // ---- composer
  function bindComposer() {
    if (readOnly) return;
    const next = globalChatScope(agentId, conversation) || (session?.compaction != null || agentRuntime.canOpen(session) ? `${agentId}\nmanaged` : null);
    if (next === composerScope) {
      if (next) settleSend(next);
      return;
    }
    // no conversation yet: what is typed stays, kept under the last bound scope
    if (!next) { saveDraft(); composerScope = null; return; }
    carryComposer(GLOBAL_CHAT_COMPOSER.get(agentId), next);
    composerScope = next;
    GLOBAL_CHAT_COMPOSER.set(agentId, next);
    view.setDraft(GLOBAL_CHAT_DRAFTS.get(next) || '');
    watchInflight(next);
    settleSend(next);
  }
  // a send that got no answer but is listed by the server has arrived
  function settleSend(scope) {
    const send = GLOBAL_CHAT_SENDS.get(scope);
    if (!send || GLOBAL_CHAT_INFLIGHT.has(scope) || ![...inputs, ...held].some(item => item?.idempotency_key === send.key)) return;
    GLOBAL_CHAT_SENDS.delete(scope);
    if (GLOBAL_CHAT_DRAFTS.get(scope) === send.text) GLOBAL_CHAT_DRAFTS.delete(scope);
    if (view.getDraft() === send.text) view.setDraft('');
    const remaining = (GLOBAL_CHAT_FILES.get(scope) || []).filter(file => !send.files.includes(file));
    if (remaining.length) GLOBAL_CHAT_FILES.set(scope, remaining); else GLOBAL_CHAT_FILES.delete(scope);
    showBanner('');
  }
  // never overwrites what `to` holds nor moves what is still being sent; an unconfirmed send goes with its text
  function carryComposer(from, to) {
    if (!from || from === to) return;
    const inflight = GLOBAL_CHAT_INFLIGHT.get(from), text = GLOBAL_CHAT_DRAFTS.get(from), files = GLOBAL_CHAT_FILES.get(from);
    if (text && !GLOBAL_CHAT_DRAFTS.has(to) && inflight?.text !== text) {
      GLOBAL_CHAT_DRAFTS.set(to, text);
      GLOBAL_CHAT_DRAFTS.delete(from);
      const send = GLOBAL_CHAT_SENDS.get(from);
      if (send?.text === text && !GLOBAL_CHAT_SENDS.has(to)) { GLOBAL_CHAT_SENDS.set(to, send); GLOBAL_CHAT_SENDS.delete(from); }
    }
    if (files?.length && !GLOBAL_CHAT_FILES.get(to)?.length && !inflight) { GLOBAL_CHAT_FILES.set(to, files); GLOBAL_CHAT_FILES.delete(from); }
  }
  // a send started by an earlier mount finishes on its own; this one shows its outcome
  function watchInflight(key) {
    const flight = GLOBAL_CHAT_INFLIGHT.get(key);
    flight?.promise.finally(() => {
      if (!live()) return;
      if (composerScope === key && view.getDraft() === flight.text && GLOBAL_CHAT_DRAFTS.get(key) !== flight.text) view.setDraft('');
      paintSession();
      void load();
    });
  }
  const saveDraft = () => {
    const scope = !readOnly && (composerScope || GLOBAL_CHAT_COMPOSER.get(agentId));
    if (!scope) return;
    const text = view.getDraft();
    if (text) GLOBAL_CHAT_DRAFTS.set(scope, text); else GLOBAL_CHAT_DRAFTS.delete(scope);
  };
  const refusalText = problem => problem.offered ? '' : (typeof agentTerminalView !== 'undefined' && agentTerminalView.refusalText(session, problem.code))
    || agentRuntime.refusalText(problem.code, problem.serverMessage) || GLOBAL_CHAT_REFUSAL_TEXT[problem.code] || 'That did not go through.';
  // One admission request.
  // The composer is held only while the session is closed; what is sent once it runs waits for the opening message (`after`).
  const opening = {
    holds: () => GLOBAL_CHAT_OPENING.has(agentId) && agentRuntime.closed(session),
    busy(scope) {
      const flight = GLOBAL_CHAT_INFLIGHT.get(scope);
      return !!flight && !(flight.opening && !agentRuntime.closed(session));
    },
    after: () => (agentRuntime.closed(session) ? null : GLOBAL_CHAT_OPENING.get(agentId) || null),
    start(text, attempt) {
      if (session?.compaction != null || attempt.pin !== null || !agentRuntime.closed(session)) return false;
      const probe = text.trim() ? text : '';
      const record = {text: probe || attempt.files.map(item => item.file.name).join(', '), probe, at: Date.now(),
        position: attempt.position, key: attempt.key, sent: false};
      GLOBAL_CHAT_OPENING.set(agentId, record);
      if (composerScope) GLOBAL_CHAT_DRAFTS.delete(composerScope);
      if (view.getDraft() === text) view.setDraft('');
      return record;
    },
    // a failed open puts the text back, ahead of anything typed meanwhile
    restore(scope, text) {
      const target = (live() && composerScope) || scope, onScreen = live() && composerScope === target;
      const now = onScreen ? view.getDraft() : GLOBAL_CHAT_DRAFTS.get(target) || '';
      const draft = !now.trim() ? text : now.includes(text) ? now : `${text}\n${now}`;
      GLOBAL_CHAT_DRAFTS.set(target, draft);
      if (onScreen) view.setDraft(draft);
    },
    end() { GLOBAL_CHAT_OPENING.delete(agentId); },
    async pin() {
      try { return coreData(await api(stateUrl(), {signal: reads.signal})).session?.binding?.binding_id || null; } catch { return null; }
    },
  };
  let freshChoice = null; // {key}: the owner chose a new conversation; the next request, and its retries, ask for one
  async function startFresh(text) {
    freshChoice = {key: null};
    try { await submit(text); } finally { if (freshChoice && freshChoice.key === null) freshChoice = null; }
  }
  const admit = async (text, key, pin, allowFresh = true) => {
    if (allowFresh && freshChoice?.key && freshChoice.key !== key) freshChoice = null;
    const fresh = allowFresh && !!freshChoice && !pin && (freshChoice.key ??= key) === key;
    try {
      const result = coreData(await post(`${base}/messages`,
        {text, idempotency_key: key, ...(pin ? {expected_binding: pin} : {}), ...(fresh ? {new_conversation: true} : {})}));
      if (fresh) freshChoice = null;
      managedBar?.clearOffer();
      return result;
    } catch (problem) {
      if (agentRuntime.isRetryable(problem?.code)) problem.keepAttempt = true; // "not yet": same request, same key
      else if (fresh) freshChoice = null;
      const offer = managedBar ? agentRuntime.newConversationOffer(problem?.code) : null;
      if (offer) {
        problem.offered = true;
        managedBar.offer(offer, () => { const draft = live() ? view.getDraft() : ''; if (draft.trim()) void startFresh(draft); });
      }
      throw problem;
    }
  };
  const COMPACTION_PIN_RACE = new Set(['validation_error', 'terminal_changed', 'stale_session']);
  async function admitCompactionAttempt(text, attempt, allowFresh = true) {
    try { return await admit(text, attempt.key, attempt.pin, allowFresh); }
    catch (problem) {
      if (!attempt.compactionUnpinned || attempt.pin !== null || !COMPACTION_PIN_RACE.has(problem?.code)) throw problem;
      let current;
      try { current = coreData(await api(stateUrl(), {signal: reads.signal})).session; } catch { throw problem; }
      attempt.pin = current?.compaction == null ? current?.binding?.binding_id ?? null : null;
      return admit(text, attempt.key, attempt.pin, allowFresh);
    }
  }
  function takeInput(item) {
    if (!item || !live()) return;
    inputs = [item, ...inputs.filter(old => old.id !== item.id)];
    repaintFollowing();
  }
  function takeHeld(item) {
    if (!item) return;
    rememberHeld(item);
    if (!live()) return;
    held = [...held.filter(old => old.id !== item.id && old.idempotency_key !== item.idempotency_key), item]
      .sort((a, b) => a.sequence - b.sequence).slice(-30);
    repaintFollowing();
  }
  function repaintFollowing() {
    const followed = view.isAtBottom();
    paintInputs();
    if (followed) view.scrollToBottom();
  }
  async function submit(text) {
    const mine = composerScope;
    const files = [...selectedFiles()], fileKey = files.map(file => file.key).join(',');
    if (!mine || (!text.trim() && !files.length) || !canSend() || (session?.compaction == null && (opening.busy(mine) || opening.holds()))) return;
    // goes after an opening message still being confirmed, and only if that one went through
    const first = session?.compaction == null ? opening.after() : null;
    if (first) {
      const waiting = {text, promise: Promise.resolve(first.promise).then(() => first.sent === true)};
      GLOBAL_CHAT_INFLIGHT.set(mine, waiting);
      paintSession();
      const sent = await waiting.promise;
      if (GLOBAL_CHAT_INFLIGHT.get(mine) === waiting) GLOBAL_CHAT_INFLIGHT.delete(mine);
      if (!live()) return;
      paintSession();
      if (sent) await submit(text);
      return;
    }
    // a known slash command is judged for this session before anything is uploaded or sent
    const catalog = commandCatalog();
    const slash = slashCommands.command(catalog || [], text);
    const action = slashCommands.sessionCommand(slash) || (!catalog && !(typeof agentTerminalView !== 'undefined' && agentTerminalView.isTerminal(session))
      ? slashCommands.sessionCommandByName(text) : null);
    const refusal = slashCommands.unavailableRefusal(slash, label);
    if (refusal) return showBanner(refusal, {error: true});
    if (action) {
      const compact = action === 'compact', name = compact ? '/compact' : '/clear';
      if (files.length) return showBanner(`Remove the attachments to run ${name}.`, {error: true});
      const run = async task => {
        try {
          await task();
          clearSessionCommandDraft(mine, text);
        } catch (problem) {
          if (live()) showBanner(refusalText(problem), {error: true, actions: compact ? [{label: 'Try again', run: () => submit(text)}] : []});
        }
      };
      if (compact) {
        const typed = String(text).trim(), command = /^\/[^\s]+/.exec(typed)?.[0] || name;
        return run(() => runCompact(typed.slice(command.length).trim()));
      }
      if (conversationMenu) void conversationMenu.confirmClear().then(cleared => { if (cleared) clearSessionCommandDraft(mine, text); });
      else if (typeof window !== 'undefined' && typeof window.confirm === 'function' && window.confirm(`Start over? ${label} forgets this chat.`)) await run(runClear);
      return;
    }
    // a retry of the same text keeps its key and pin, so a lost answer never becomes a second message
    let attempt = GLOBAL_CHAT_SENDS.get(mine);
    if (attempt?.text !== text || attempt.fileKey !== fileKey) {
      attempt = {text, fileKey, files, key: newRequestId(), pin: session?.compaction != null ? null : liveBinding()?.binding_id ?? null,
        compactionUnpinned: session?.compaction != null, position: newestPosition()};
    }
    GLOBAL_CHAT_SENDS.set(mine, attempt);
    const forget = () => { if (GLOBAL_CHAT_SENDS.get(mine) === attempt) GLOBAL_CHAT_SENDS.delete(mine); };
    const opened = opening.start(text, attempt);
    // recorded before the request starts, so one that ends at once also clears it
    const flight = {text, opening: !!opened};
    GLOBAL_CHAT_INFLIGHT.set(mine, flight);
    const run = (async () => {
      try {
        const references = [];
        // the first file for a sleeping agent opens its session: what follows names the binding that came up
        const repin = async () => {
          const pin = await opening.pin();
          if (!pin) return;
          attempt.pin = pin;
          for (const item of attempt.files) if (item.saved) item.savedPin = pin;
        };
        for (const item of attempt.files) {
          if (!item.saved || item.savedPin !== attempt.pin) {
            try {
              item.saved = coreData(await api(`${base}/attachments`, {method: 'POST', headers: {'Content-Type': 'application/octet-stream',
                'X-File-Name': encodeURIComponent(item.file.name), 'Idempotency-Key': `${item.key}:${attempt.pin}`,
                ...(attempt.pin ? {'X-Chat-Binding': attempt.pin} : {})}, body: item.file}));
              item.savedPin = attempt.pin;
            } catch (error) { error.fileName = item.file.name; throw error; }
            if (attempt.pin === null && item.saved.held === true) attempt.heldUpload = true;
            if (attempt.pin === null && !attempt.heldUpload) await repin();
          }
          references.push(item.saved.reference);
        }
        if (attempt.pin === null && references.length && !attempt.heldUpload) await repin();
        const payload = references.length ? [text, references.join('\n')].filter(part => part.trim()).join('\n\n') : text;
        if (payload.length > GLOBAL_CHAT_MAX) {
          const error = new Error('Message too long');
          error.code = 'message_too_long';
          throw error;
        }
        const result = await admitCompactionAttempt(payload, attempt);
        if (opened) opened.sent = true;
        const accept = scope => globalChatAccept(scope, payload, result.input, attempt.position, !!slash);
        if (result.held === true) takeHeld(result.input);
        else {
          accept(mine);
          if (composerScope && composerScope !== mine) accept(composerScope);
        }
        forget();
        if (GLOBAL_CHAT_DRAFTS.get(mine) === text) GLOBAL_CHAT_DRAFTS.delete(mine);
        const sent = new Set(attempt.files.map(file => file.key));
        const remaining = (GLOBAL_CHAT_FILES.get(mine) || []).filter(file => !sent.has(file.key));
        if (remaining.length) GLOBAL_CHAT_FILES.set(mine, remaining); else GLOBAL_CHAT_FILES.delete(mine);
        if (live() && composerScope === mine) {
          if (view.getDraft() === text) view.setDraft('');
          showBanner('');
        }
        if (typeof agentTerminalView !== 'undefined') {
          agentTerminalView.finishInTerminal(slash, text, session, label, options.openTerminal, words => showBanner(words, {brief: true}));
        }
        if (result.held !== true) takeInput(result.input);
        if (live()) { view.scrollToBottom(); void load(); }
      } catch (problem) {
        if (opened) opening.restore(mine, text);
        if (GLOBAL_CHAT_REFUSALS.has(problem.code) && !problem.keepAttempt) forget();
        if (live() && composerScope === mine) {
          if (problem.code === 'message_too_long') showBanner('Shorten your message and send it again.', {error: true});
          else showBanner(problem.fileName ? `Couldn't attach ${problem.fileName}.${problem.code ? ` ${problem.message}` : ''}`
            : GLOBAL_CHAT_REFUSALS.has(problem.code) ? refusalText(problem) : "Couldn't confirm that your message arrived.",
          {error: true, actions: [{label: 'Try again', run: () => submit(view.getDraft())}]});
        }
        if (['capture_not_ready', 'terminal_changed', 'terminal_offline'].includes(problem.code)) void load();
      } finally {
        if (GLOBAL_CHAT_INFLIGHT.get(mine) === flight) GLOBAL_CHAT_INFLIGHT.delete(mine);
        if (opened) opening.end();
        if (live()) paintSession();
      }
    })();
    flight.promise = run;
    if (opened) opened.promise = run;
    paintSession();
    if (opened && live()) view.scrollToBottom();
    await run;
  }
  // A definitely undelivered input is resent only on request, under a new key that its own retries keep.
  // `id` names the resend in RESENDS and HIDDEN; `binding` gives a first request its pin.
  async function resend(id, text, binding, send, retryAgain) {
    const request = GLOBAL_CHAT_RESENDS.get(id) || {key: newRequestId(), ...binding(), position: newestPosition()};
    request.pending = true;
    GLOBAL_CHAT_RESENDS.set(id, request);
    const scope = composerScope;
    paintSession();
    try {
      const result = await send(request);
      GLOBAL_CHAT_RESENDS.delete(id);
      GLOBAL_CHAT_HIDDEN.add(id);
      if (result.held === true) takeHeld(result.input);
      else {
        globalChatAccept(scope, text, result.input, request.position);
        takeInput(result.input);
      }
      showBanner('');
      void load();
    } catch (problem) {
      request.pending = false;
      const refused = GLOBAL_CHAT_REFUSALS.has(problem.code);
      if (refused && !problem.keepAttempt) GLOBAL_CHAT_RESENDS.delete(id);
      if (live()) showBanner(refused ? refusalText(problem) : "Couldn't confirm that your message arrived.",
        {error: true, actions: [{label: 'Try again', run: retryAgain}]});
    } finally { if (live()) paintSession(); }
  }
  function resendInput(id) {
    const item = inputs.find(row => row.id === id);
    if (!item?.body || !ownerChat(item) || !['failed', 'undelivered'].includes(item.state) || !canSend() || !viewingLive()) return;
    return resend(id, item.body, () => ({pin: liveBinding().binding_id}),
      async request => ({input: (await admit(item.body, request.key, request.pin)).input}), () => resendInput(id));
  }
  // a new request, so a new hold cannot reuse the settled key
  function resendHeld(id) {
    const item = held.find(row => String(row.id) === String(id));
    if (!item?.body || item.state !== 'undelivered' || !canSend()) return;
    return resend(`held:${item.id}`, item.body,
      () => ({pin: session?.compaction != null ? null : liveBinding()?.binding_id ?? null, compactionUnpinned: session?.compaction != null}),
      request => admitCompactionAttempt(item.body, request, false), () => resendHeld(id));
  }

  view = mountChatView(root, {
    logLabel: `Conversation with ${label}`, composerLabel: `Message ${label}`, placeholder: `Message ${label}…`, maxLength: GLOBAL_CHAT_MAX,
    olderOnScroll: true, footer: sessionLine,
    onDraft: () => {
      saveDraft();
      const pending = GLOBAL_CHAT_SENDS.get(composerScope);
      // changed text is a new message: what was said about the earlier one goes
      if (pending && pending.text !== view.getDraft() && !GLOBAL_CHAT_INFLIGHT.has(composerScope)) {
        GLOBAL_CHAT_SENDS.delete(composerScope);
        if (!reconnecting) showBanner('');
      }
    },
    onSubmit: text => { if (!readOnly) void submit(text); },
    onStop: () => { if (readOnly || !managedBar) return; void managedBar.stop(); paintSession(); },
    onTask: readOnly ? null : openReference,
    onReference: readOnly ? null : openReference,
    onFilePreview: ref => agentFilePreviewOpen(ref),
    onFiles: files => {
      if (!composerScope || !canSend() || (session?.compaction == null && (opening.busy(composerScope) || opening.holds())) || !files.length) return;
      if (files.length + selectedFiles().length > 10 || files.some(file => file.size > 25 * 1024 * 1024)) {
        showBanner('Choose up to 10 files, each 25 MB or smaller.', {error: true});
        return;
      }
      GLOBAL_CHAT_FILES.set(composerScope, [...selectedFiles(), ...files.map(file => ({key: newRequestId(), file}))]);
      // an opening message still being confirmed keeps its request for a retry
      if (!GLOBAL_CHAT_INFLIGHT.has(composerScope)) GLOBAL_CHAT_SENDS.delete(composerScope);
      showBanner('');
      paintSession();
    },
    onAttachmentRemove: key => {
      if (!composerScope || (session?.compaction == null && (opening.busy(composerScope) || opening.holds()))) return;
      GLOBAL_CHAT_FILES.set(composerScope, selectedFiles().filter(file => file.key !== key));
      if (!GLOBAL_CHAT_INFLIGHT.has(composerScope)) GLOBAL_CHAT_SENDS.delete(composerScope);
      paintSession();
    },
    onOlder: () => loadOlder(),
    mountSignoff: readOnly ? null : (ref, host) => sgChatMount(ref, host, {active: () => !disposed}),
    onViewportChange: () => { scheduleRead(); queueTrim(); },
    onEmptyAction: action => { if (action === 'terminal') options.openTerminal?.(); },
    onPendingAction: (action, id) => {
      if (readOnly) return;
      if (action === 'resend') void (String(id).startsWith('held:') ? resendHeld(String(id).slice(5)) : resendInput(id));
      else if (action === 'dismiss') { GLOBAL_CHAT_HIDDEN.add(id); paintInputs(); }
    },
  });
  if (watcherView) {
    turnOnBar = document.createElement('div');
    turnOnBar.className = 'gchat-turn-on';
    turnOnBar.hidden = true;
    turnOnBar.innerHTML = '<span>The Watcher is off.</span><button type="button" class="btn-line btn-sm">Turn on</button>';
    turnOnBar.lastElementChild.onclick = () => { void turnOn(); };
    root.append(turnOnBar);
  }
  async function readTurnOn() {
    const mine = ++turnOnReads;
    try {
      const found = coreData(await api('/root/sessions?state=active', {signal: reads.signal})).watcher;
      if (mine === turnOnReads && live()) turnOnBar.hidden = !(found?.id === agentId && found.can_turn_on === true);
    } catch {} // the next load reads it again
  }
  async function turnOn() {
    const button = turnOnBar.lastElementChild;
    button.disabled = true;
    try {
      coreData(await post(`${base}/turn-on`, {}));
      turnOnReads++; // a read begun before this answer is stale
      turnOnBar.hidden = true;
      if (live()) void load();
    } catch (problem) { if (live()) showBanner(refusalText(problem), {error: true}); }
    finally { button.disabled = false; }
  }

  // A new mount shows the agent's draft at once; the first state binds it to a conversation.
  if (!readOnly && GLOBAL_CHAT_COMPOSER.has(agentId)) {
    const scope = GLOBAL_CHAT_COMPOSER.get(agentId), send = GLOBAL_CHAT_SENDS.get(scope);
    // after a reload an opening message's answer never comes: its text is back until the server lists it
    if (send?.text && !GLOBAL_CHAT_DRAFTS.has(scope) && !GLOBAL_CHAT_INFLIGHT.has(scope)) GLOBAL_CHAT_DRAFTS.set(scope, send.text);
    view.setDraft(GLOBAL_CHAT_DRAFTS.get(scope) || '');
  }
  paint();
  // Slash commands
  if (!readOnly && view.elements?.input && view.elements?.composer) {
    slashMenu = slashCommands.attach({input: view.elements.input, form: view.elements.composer, commands: commandCatalog});
    cleanups.push(() => slashMenu.dispose());
  }
  if (typeof testingModeSubscribe === 'function') cleanups.push(testingModeSubscribe(() => { if (live()) { paintEntries('preserve'); fillShown(); } }));
  if (hasContext && view.elements?.composer) {
    contextStatus = chatSessionsPanelMount(view.elements.composer, {agent, visible: contextVisible, onChange: paintSession, workingTag, openSession});
    cleanups.push(() => contextStatus.dispose());
  }

  const stateUrl = () => `${base}?limit=${GLOBAL_CHAT_PAGE}`;
  const LOAD_FAILED = "Couldn't load this chat.";
  const loadFailed = run => showBanner(LOAD_FAILED, {error: true, actions: [{label: 'Try again', run}]});
  // That page as last read and as the stream last brought it, each {tag, data}: what the next difference can start from.
  let pageRead = null, pageBrought = null;
  async function load(reset = false) {
    if (loading) { again = true; return; }
    loading = true;
    const mine = generation;
    try {
      const data = coreData(await api(stateUrl(), {signal: reads.signal}));
      if (!live() || mine !== generation) return;
      pageRead = data.tag ? {tag: data.tag, data} : null;
      // the stream may have brought a newer page meanwhile
      showPage(pageBrought?.data.cursor > data.cursor ? pageBrought.data : data, reset);
    } catch {
      if (live() && mine === generation) { paintSession(); loadFailed(() => load()); retry(() => load()); }
    } finally {
      if (mine === generation) {
        loading = false;
        if (again && live()) { again = false; void load(); }
      }
    }
  }
  // a page of the newest entries, read or brought by the stream
  function showPage(data, reset = false) {
    const id = globalChatKey(data.conversation), page = data.entries || [];
    const linked = globalChatKey(data.conversation?.continues), wasLinked = globalChatKey(conversation?.continues);
    // A compaction opens a fresh conversation: the one on screen stays above it. The link is recorded a moment later, so a
    // fresh one naming no predecessor is carried too (`settleCarried`). Each of the Watcher's is another run.
    const carried = !watcherView && !reset && !!shown && !!id && id !== shown && data.older == null && (!linked || linked === shown);
    // a page starting after everything held cannot be joined to it
    const gap = data.older != null && page.length && page[0].position > newestPosition() && entries.size > 0;
    const fresh = !carried && (reset || shown === undefined || id !== shown || gap);
    if (carried) {
      if (earlier.at(-1)?.since) earlier.length = 0; // its link never came
      earlier.push({conversation, entries: new Map(entries), older, ...(linked ? {} : {since: Date.now()})});
    }
    if (fresh) earlier.length = 0;
    if (carried || fresh) { clears++; entries.clear(); older = data.older; }
    const bring = fresh || (!carried && (settleCarried(linked) || linked !== wasLinked));
    shown = id;
    session = data.session;
    conversation = data.conversation;
    inputs = data.inputs || [];
    held = data.held || [];
    lastRead = Math.max(fresh && reset ? 0 : lastRead, data.last_read_sequence || 0);
    cursor = fresh && reset ? data.cursor || 0 : Math.max(cursor, data.cursor || 0);
    page.forEach(entry => entries.set(entry.id, entry));
    bindComposer();
    if (fresh || bannerText === LOAD_FAILED) showBanner('');
    paintEntries(fresh ? 'bottom' : 'auto');
    if (fresh && typeof uiSpeed !== 'undefined') uiSpeed.ready('chat');
    trimLoaded();
    void contextStatus?.refresh();
    if (turnOnBar) void readTurnOn();
    if (!stream) connect();
    // a conversation loaded to its own top brings in the newest page of the one it continues
    if (bring && older == null && !earlier.length && linked) void loadOlder(GLOBAL_CHAT_PAGE);
    fillShown();
  }
  // drops a carried conversation (true) on another link, or none after a while, once the reader is at the bottom
  function settleCarried(linked) {
    const part = earlier.at(-1);
    if (!part?.since) return false;
    if (linked === globalChatKey(part.conversation)) { delete part.since; return false; }
    if ((!linked && Date.now() - part.since < GLOBAL_CHAT_LINK_WAIT) || !view.isAtBottom()) return false;
    clears++;
    earlier.length = 0;
    return true;
  }
  // grows the oldest loaded conversation: by its next older page, or at its top by the one it continues
  async function loadOlder(limit = GLOBAL_CHAT_OLDER) {
    const part = earlier[0] || null, target = part ? part.conversation : conversation, before = part ? part.older : older;
    const mine = generation, requested = viewedKey(), epoch = clears, previous = before == null ? target?.continues || null : null;
    if ((before == null && !previous) || !target || olderBusy) return;
    olderBusy = true;
    paint();
    let unseen = false; // a page with nothing to draw is followed by the next at once
    try {
      const data = coreData(await api(previous ? `${base}?limit=${limit}${globalChatQuery(previous)}`
        : `${base}/history?before=${before}&limit=${limit}${globalChatQuery(target)}`, {signal: reads.signal}));
      if (!live() || mine !== generation || epoch !== clears || viewedKey() !== requested) return;
      const page = data.entries || [];
      if (previous) {
        if (globalChatKey(data.conversation) !== globalChatKey(previous)) return;
        earlier.unshift({conversation: data.conversation, entries: new Map(page.map(entry => [entry.id, entry])), older: data.older ?? null});
      } else {
        const into = part ? part.entries : entries;
        page.forEach(entry => { if (!into.has(entry.id)) into.set(entry.id, entry); });
        if (part) part.older = data.older ?? null; else older = data.older ?? null;
      }
      if (bannerText === LOAD_FAILED) showBanner('');
      unseen = page.length > 0 && !page.some(shownInChat);
      paintEntries('prepend');
    } catch { if (live()) loadFailed(() => loadOlder(limit)); }
    finally { olderBusy = false; if (live()) paint(); }
    if (unseen && live() && olderAbove()) await loadOlder(limit);
  }
  const fillShown = () => {
    if (!olderBusy && olderAbove() && !loadedParts().some(part => [...part.entries.values()].some(shownInChat))) void loadOlder(GLOBAL_CHAT_PAGE);
  };
  // At the bottom with more than MAX drawn entries, the oldest go until KEEP remain. A part that loses some gets `older` = its
  // oldest kept position; entries of one position stay together, and the followed conversation is never emptied.
  function trimLoaded() {
    if (!live()) return false;
    const parts = loadedParts(), drawn = part => [...part.entries.values()].filter(shownInChat).length;
    let drop = parts.reduce((sum, part) => sum + drawn(part), 0) - GLOBAL_CHAT_LOADED_KEEP, changed = false;
    if (drop + GLOBAL_CHAT_LOADED_KEEP <= GLOBAL_CHAT_LOADED_MAX || !view.isAtBottom()) return false;
    for (const part of parts) {
      if (drop <= 0) break;
      const sorted = [...part.entries.values()].sort((a, b) => a.position - b.position);
      let cut = 0;
      for (let taken = 0; cut < sorted.length && taken < drop; cut++) if (shownInChat(sorted[cut])) taken++;
      while (cut > 0 && cut < sorted.length && sorted[cut].position === sorted[cut - 1].position) cut++;
      if (cut < sorted.length) {
        sorted.slice(0, cut).forEach(entry => part.entries.delete(entry.id));
        if (part.entries === entries) older = sorted[cut].position; else part.older = sorted[cut].position;
        changed = true;
        break;
      }
      if (part.entries === entries) break;
      earlier.splice(earlier.indexOf(part), 1);
      drop -= drawn(part);
      changed = true;
    }
    if (!changed) return false;
    clears++; // an older page asked for before this would land above the wrong part
    paintEntries('bottom');
    return true;
  }
  // the view reports a viewport change from inside its render, so the trim waits
  function queueTrim() {
    if (queueTrim.queued) return;
    queueTrim.queued = true;
    queueMicrotask(() => { queueTrim.queued = false; trimLoaded(); });
  }

  // ---- the event stream
  function closeStream() { if (stream) { stream.close(); stream = null; } }
  // a tab hidden this long (ms) gives up its stream; returning reads the page and replays from its cursor
  const HIDDEN_STREAM_GRACE = 30000;
  listen(document, 'visibilitychange', () => {
    clearTimeout(parkTimer);
    if (document.hidden) {
      parkTimer = setTimeout(() => { if (document.hidden && live()) { parked = true; clearTimeout(retryTimer); closeStream(); } }, HIDDEN_STREAM_GRACE);
    } else if (parked) {
      parked = false;
      if (live() && !finished) void load();
    }
  });
  function retry(action) {
    clearTimeout(retryTimer);
    if (!live()) return;
    retryTimer = setTimeout(() => { if (live()) void action(); }, retryDelay);
    retryDelay = Math.min(retryDelay * 2, 15000);
  }
  // A managed agent's activity changes often. The summary of an event without the page shows before the page read lands; a change of open or off waits.
  function showManagedEvent(data) {
    const summary = data?.managed;
    if (!summary || typeof summary !== 'object' || !session?.managed) return;
    if ((summary.open !== false) !== (session.managed.open !== false)
      || ('off' in summary && (summary.off === true) !== (session.managed.off === true))) return;
    session = {...session, managed: {...session.managed, ...summary}};
    paintSession();
  }
  function connect() {
    closeStream();
    if (!live()) return;
    if (document.hidden) { parked = true; return; }
    const known = pageRead ? `&page=${GLOBAL_CHAT_PAGE}&tag=${encodeURIComponent(pageRead.tag)}` : ''; // an older server gives no tag
    const source = stream = new EventSource(evUrl(`${base}/events?cursor=${cursor}${known}`));
    let keys;
    source.addEventListener('open', () => {
      retryDelay = 1000;
      if (streamDown) { streamDown = false; paintSession(); }
      if (bannerText && reconnecting) { showBanner(''); void load(); }
    });
    source.addEventListener('chat', event => {
      let item;
      try { item = JSON.parse(event.data); } catch { return; }
      if (!item) return;
      if (item.page) {
        const {base: from, tag} = item.page;
        keys = item.page.keys || keys;
        const page = applyDifference([pageBrought, pageRead].find(one => one && one.tag === from), item.page, keys);
        if (page) {
          pageBrought = page;
          // a page older than the one a read already brought is only what the next difference starts from
          const news = tag !== from && page.data.cursor >= cursor;
          cursor = Math.max(cursor, item.cursor);
          if (news) showPage(page.data);
          return;
        }
      }
      if (item.cursor <= cursor) return;
      cursor = item.cursor;
      if (item.kind === 'changed') { showManagedEvent(item.data); void load(); }
    });
    source.addEventListener('reset', () => {
      // a restored installation: outstanding reads are obsolete
      closeStream();
      generation++;
      loading = again = false;
      cursor = lastRead = 0;
      pageRead = pageBrought = null;
      invalidatePage();
      void load(true);
    });
    source.addEventListener('done', () => {
      closeStream();
      finished = true;
      streamDown = false;
      showBanner('This chat is no longer available.', {error: true});
      paintSession();
    });
    source.onerror = () => {
      if (!live()) return;
      streamDown = true;
      paintSession();
      showBanner('Reconnecting…');
      reconnecting = true;
      // the browser retries a dropped stream itself; a closed one needs a new connection
      if (source.readyState === EventSource.CLOSED) { stream = null; retry(connect); }
    };
  }

  function takeoverShell(title, onBack) {
    const node = document.createElement('div');
    node.className = 'gchat-takeover';
    node.dataset.takeover = 'paired';
    node.innerHTML = `<div class="gchat-takeover-head"><button type="button" class="btn-line btn-sm gchat-takeover-back" title="Back to Chat"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m15 18-6-6 6-6"/></svg><span>Chat</span></button><span class="gchat-takeover-title"></span></div><div class="gchat-takeover-body"></div>`;
    node.querySelector('.gchat-takeover-title').textContent = title || '';
    const back = node.querySelector('.gchat-takeover-back');
    back.onclick = () => onBack?.();
    return {node, back, head: node.firstElementChild, body: node.lastElementChild};
  }
  function pairedLeavable() {
    if (pairedConversation?.canLeave?.() !== false) return true;
    pairedConversation.say?.(PAIRED_THREAD_BUSY, {error: true});
    return false;
  }
  function dropPaired() {
    pairedConversation?.dispose?.();
    pairedConversation = pairedHost = null;
  }
  function endTakeover(over) {
    if (!over || over.dead) return;
    over.dead = true;
    if (takeover === over) takeover = null;
    over.chat?.dispose();
    globalChatPairedNotify(null);
  }
  // closes an expert chat (js/expert-chat.js), thread or read-only view; false while a thread cannot be left
  function leaveTakeovers() {
    if (disposed || !pairedLeavable()) return false;
    if (pane.querySelector(':scope > .xchat')) window.expertAgentsCloseChat?.();
    dropPaired();
    endTakeover(takeover);
    return true;
  }
  function showMainChat() {
    if (!leaveTakeovers()) return false;
    if (pane.firstElementChild !== root) { pane.replaceChildren(root); void load(true); void contextStatus?.refresh(true); }
    return true;
  }
  // a read-only view of a session, or of the Watcher (`item.watcher`), in this chat's place
  function openSession(item) {
    if (typeof item?.id !== 'string' || !item.id || !leaveTakeovers()) return false;
    const shell = takeoverShell(item.title || 'Session', () => {
      if (takeover !== selected || selected.dead || disposed) return;
      endTakeover(selected);
      pane.replaceChildren(root);
      root.querySelector(`[data-session-id="${CSS.escape(item.id)}"] .wfpanel-session-title`)?.focus({preventScroll: true});
      void load(true);
      void contextStatus?.refresh(true);
    });
    shell.node.dataset.takeover = 'session';
    const selected = takeover = {node: shell.node, dead: false, chat: null};
    pane.replaceChildren(shell.node);
    shell.back.focus({preventScroll: true});
    selected.chat = mountGlobalChat(shell.body, {agent_id: item.id, display_name: item.title || 'Session', role: {id: 'session'}},
      {readOnly: true, watcher: item.watcher === true});
    return true;
  }
  async function selectPairedSource(source, requested, onUnavailable, onReference, onBack) {
    if (!live() || !source?.type || !source.id || requested < pairedGeneration || pairedConversation?.canLeave?.() === false) return false;
    pairedGeneration = requested;
    const project = source.project_id == null ? null : (state.projects || []).find(candidate =>
      candidate.id === source.project_id || candidate.project_id === source.project_id || candidate.slug === source.project_id)?.slug || null;
    if (source.project_id != null && !project) return false;
    dropPaired();
    endTakeover(takeover);
    // Chat always leads back, even once the Focus view that opened the thread has gone
    const shell = takeoverShell(source.label || '', async () => {
      if (!pairedLeavable()) return;
      if (await onBack?.() !== false || takeover !== thread || thread.dead || disposed) return;
      clearPairedSource();
    });
    const thread = takeover = {node: shell.node, dead: false};
    if (onReference) {
      const details = document.createElement('button');
      details.type = 'button';
      details.className = 'btn-line btn-sm gchat-thread-details';
      details.textContent = source.type === 'project' ? 'Open project' : 'Open details';
      details.onclick = () => onReference({...source});
      shell.head.append(details);
    }
    pairedHost = document.createElement('div');
    pairedHost.className = 'gchat-paired-record';
    shell.body.append(pairedHost);
    pane.replaceChildren(shell.node);
    const projectId = source.project_id ?? null;
    const privateSource = {type: source.type, id: source.id, ...(projectId == null ? {} : {project_id: projectId})};
    pairedConversation = conversationMount(pairedHost, {type: source.type, id: source.id, project, revision: null}, {
      inlineComposer: true, related: true, privateGlobal: true, privateSource,
      isVisible: () => live() && pairedHost?.isConnected && !pane.closest('[hidden]') && !document.hidden,
      onUnavailable: () => onUnavailable?.(privateSource),
      openReference: ref => onReference?.(ref),
    });
    pairedConversation?.expand?.();
    globalChatPairedNotify(source);
    return true;
  }
  function clearPairedSource(requested) {
    if ((requested != null && requested < pairedGeneration) || pairedConversation?.canLeave?.() === false) return false;
    pairedGeneration = requested ?? pairedGeneration + 1;
    const paired = !!(pairedConversation || pairedHost);
    dropPaired();
    if (disposed) return true;
    endTakeover(takeover);
    // with nothing paired, leaving Focus must not disturb the live conversation
    if (!paired && pane.firstElementChild === root) return true;
    pane.replaceChildren(root);
    void load(true);
    return true;
  }
  function dispose() {
    disposed = true;
    generation++;
    reads.abort();
    const pairedNode = pairedHost, takenNode = takeover?.node;
    endTakeover(takeover);
    dropPaired();
    closeStream();
    clearTimeout(retryTimer);
    clearTimeout(readTimer);
    clearTimeout(parkTimer);
    saveDraft();
    cleanups.splice(0).forEach(cleanup => cleanup());
    view.dispose();
    if ([takenNode, pairedNode, root].includes(pane.firstElementChild)) pane.replaceChildren();
  }

  void load();
  return {agentId, openSession, showMainChat, selectPairedSource, pairedCanLeave: () => pairedConversation?.canLeave?.() !== false,
    clearPairedSource, dispose, focus: () => view.focusComposer()};
}
