// Record and Action threads: one private owner–Ordubashy conversation per source; no request names an agent, peer or team channel.
const conversationStates = new Map();
let conversationMountId = 0;
function conversationKey(source) { return `${source.type}:${source.project || 'global'}:${source.id}`; }
const conversationDrafts = typeof draftStore === 'function' ? draftStore('qorqut.draft.thread.') : null;
// A comment that may have arrived is kept with its request key, so resending it after a reload is the same request.
function conversationKeep(s) {
  const request = s.submission;
  conversationDrafts?.save(s.source, s.text);
  conversationDrafts?.save(`${s.source}:sending`, request?.body == null ? '' : JSON.stringify({text: request.text, body: request.body, idempotency_key: request.idempotency_key}));
}
// Shared by every mount of one source.
function conversationState(source) {
  const key = conversationKey(source);
  if (!conversationStates.has(key)) {
    let submission = null;
    try {
      const kept = conversationDrafts?.read(`${key}:sending`);
      if (kept) submission = {...JSON.parse(kept), files: []};
    } catch {}
    conversationStates.set(key, {source: key, text: submission ? submission.text : conversationDrafts?.read(key) || '', submission,
      files: [], notes: [], participants: [], loaded: false, before: null, mounts: new Set(), conversation: null, readState: null});
  }
  return conversationStates.get(key);
}
function conversationPersonName(person) {
  const profile = typeof globalAgentProfile === 'function' ? globalAgentProfile(person.created_by || person.actor_id) : null;
  return person.created_by_name || person.author_name || person.display_name || person.name || profile?.display_name || profile?.name || 'Unknown participant';
}
function messagePreview(body, summary) {
  const words = String(summary || plainSafeLinks(body) || '').trim().split(/\s+/u).filter(Boolean);
  return words.slice(0, 10).join(' ') + (words.length > 10 ? '…' : '');
}
async function conversationRequest(promise) {
  let timer;
  const late = new Promise((_, reject) => {
    timer = setTimeout(() => reject(Object.assign(new Error('The request took too long. Try again.'), {code: 'request_timeout'})), 15000);
  });
  try { return await Promise.race([promise, late]); } finally { clearTimeout(timer); }
}
// A mount without its own project slug calls Global and names the owning project inside the source.
async function conversationPrivateCall(source, adapter, operation, args, options = {}) {
  const global = adapter.privateGlobal !== undefined ? !!adapter.privateGlobal : !source.project;
  const named = adapter.privateSource || {type: source.type, id: source.id, ...(global && source.project_id ? {project_id: source.project_id} : {})};
  const path = global ? '/root' : `/project/${encodeURIComponent(source.project)}`;
  return coreData(await conversationRequest(post(`${path}/operations/${operation}`, {scope: global ? 'global' : 'project', source: named, ...args, ...options})));
}
const CONVERSATION_TEXT = {load: "Couldn't load this conversation.", unconfirmed: "Couldn't confirm that your comment arrived.", changed: 'This conversation changed. Review it before you send again.'};
// the source is gone or no longer readable
const CONVERSATION_GONE = ['forbidden', 'not_found', 'policy_denied', 'invalid_principal'];
// send refusals after which the retry is dropped and the owner reviews the draft
const CONVERSATION_REVIEW = ['revision_conflict', 'stale_signoff', ...CONVERSATION_GONE];
function conversationRefLabel(ref) {
  return ref.label || {signoff: 'Signoff', task: 'Task', table: 'Table', project: 'Project', reference: 'Reference', action: 'Action', file: 'File', agent: 'Agent', tab: 'Browser tab'}[ref.type] || 'Reference';
}
// A reply's Signoff is drawn inside the reply, unless Needs your input already lists it.
function conversationInlineSignoff(note, ref, linked) {
  const owner = note.entry_kind === 'system' || (note.is_owner ?? (note.author_kind === 'human'));
  return !owner && ref.type === 'signoff' && !ref.unavailable && !linked.has(conversationRecordKey(ref));
}
function conversationNoteRefs(note) {
  return (note.refs || []).map((ref, index) => ({key: `ref${index}`, label: conversationRefLabel(ref), disabled: !!ref.unavailable, value: ref}));
}
// Replies are named (once per run) only when more than one participant replies.
function conversationEntries(notes, adapter, linked = new Set()) {
  const system = note => note.entry_kind === 'system';
  const own = note => !system(note) && (note.is_owner ?? (note.author_kind === 'human'));
  const repliers = new Set(notes.filter(note => !system(note) && !own(note)).map(note => note.author_id || note.created_by || ''));
  let previous = null;
  return notes.map(note => {
    const notice = system(note), owner = own(note), inline = ref => conversationInlineSignoff(note, ref, linked);
    const entry = {
      key: note.id, speaker: notice ? 'notice' : owner ? 'user' : 'agent', text: note.body || '', timestamp: note.created_at,
      recorder: note.recorder_kind === 'agent' ? 'agent' : undefined,
      references: conversationNoteRefs(note).filter(({value}) => !inline(value)),
      typedReferences: (note.refs || []).filter(inline).map(conversationTypedRef), actions: [],
    };
    if (note.title && note.title !== 'Message') entry.title = note.title;
    const sender = notice ? null : `${note.author_id || note.created_by || ''}:${note.recorder_id || ''}`;
    if (!notice && note.author_id && note.recorder_id && note.author_id !== note.recorder_id) {
      entry.author = {name: `${conversationPersonName(note)} · ${note.attribution?.kind === 'owner_intent' ? 'interpreted' : 'recorded'} by ${note.recorder_name || 'Ordubashy'}`};
      entry.showAuthor = true;
    } else if (!notice && !owner && repliers.size > 1) {
      entry.author = {name: conversationPersonName(note)};
      entry.showAuthor = previous !== sender;
    }
    previous = sender;
    return entry;
  });
}
// Task comments are activity, never private messages.
function conversationActivityEntry(note) {
  const author = conversationPersonName(note), relayed = note.author_id && note.recorder_id && note.author_id !== note.recorder_id;
  return {
    key: `progress:${note.id}`, timestamp: note.created_at, text: note.body || '',
    activity: {
      preview: messagePreview(note.body, note.summary) || 'Progress note', author, time: sjTime(note.created_at), dateTime: sjDateTime(note.created_at),
      attribution: relayed ? `${author} · ${note.attribution?.kind === 'owner_intent' ? 'interpreted' : 'recorded'} by ${note.recorder_name || 'Ordubashy'}` : '',
    },
    references: conversationNoteRefs(note),
  };
}
function conversationRecordKey(record) { return `${record.type}:${record.project_id || 'global'}:${record.id}`; }
function conversationTypedRef(ref) {
  const slug = ref.project_slug || (ref.project_id && (state.projects || []).find(b => b.id === ref.project_id || b.project_id === ref.project_id)?.slug) || null;
  return {...ref, project_id: ref.project_id || null, project_slug: slug, available: !(ref.project_id && !slug)};
}
// Never a message; a record whose project cannot be resolved is unavailable rather than rerouted.
function conversationRecordEntry(record) {
  const {type} = record, {project_id, project_slug, available} = conversationTypedRef(record);
  const value = project_slug ? {...record, project_slug} : record;
  // a Project is its own scope and needs no slug
  const typed = {type, id: record.id, project_id, project_slug, label: record.label, state: record.state, available: !record.unavailable && (type === 'project' || available)};
  const entry = {key: `related:${conversationRecordKey(record)}`, speaker: 'reference', referenceOnly: true, timestamp: record.created_at, references: [], typedReferences: []};
  if (type === 'signoff' || type === 'project') {
    entry.typedReferences.push(typed);
    if (type === 'project' && typed.available) entry.references.push({key: 'open', label: 'Open Project', value});
  } else if (type === 'task') {
    entry.referenceRow = 'task';
    entry.typedReferences.push({...value, ...typed});
  } else {
    if (type === 'action') entry.referenceRow = 'action';
    entry.references.push({key: 'open', label: record.label || (type === 'action' ? 'Action' : 'Related item'), disabled: !!record.unavailable, value});
  }
  return entry;
}
function conversationRelatedRecords(s, source, linked = new Set()) {
  const records = [...(s.related || [])];
  // the relationships query does not return the source signoff itself
  if (source.type === 'signoff') records.unshift({...source, label: 'Signoff'});
  for (const note of s.notes) for (const ref of note.refs || []) {
    if (ref.type === 'signoff' && !ref.unavailable && !conversationInlineSignoff(note, ref, linked)) records.push({...ref, created_at: note.created_at});
  }
  return [...new Map(records.map(record => [conversationRecordKey(record), record])).values()];
}
function conversationTimeline(s, adapter, source) {
  const linked = new Set((s.inputRequests || []).filter(request => !request.unavailable).map(conversationRecordKey));
  const entries = conversationEntries(s.notes, adapter, linked);
  if (!adapter.related) return entries;
  const earliest = s.before ? s.notes[0]?.created_at : null;
  for (const record of conversationRelatedRecords(s, source, linked)) {
    if (!linked.has(conversationRecordKey(record)) && !(earliest && record.created_at < earliest)) entries.push(conversationRecordEntry(record));
  }
  return entries.sort((a, b) => (a.timestamp || '').localeCompare(b.timestamp || ''));
}
// Cards stay mounted across polls.
function conversationInputMount(host, options = {}) {
  const cards = new Map(), heading = document.createElement('p');
  heading.className = 'conversation-input-heading';
  heading.textContent = 'Needs your input';
  host.append(heading);
  const keepOnly = wanted => {
    for (const [key, card] of cards) if (!wanted.has(key)) {
      card.view?.dispose();
      options.onRemove?.(card.view);
      card.node.remove();
      cards.delete(key);
    }
  };
  return {
    update(requests = []) {
      const wanted = new Set();
      for (const request of requests) {
        const key = request.unavailable ? `unavailable:${request.link_id}` : conversationRecordKey(request);
        wanted.add(key);
        if (cards.has(key)) continue;
        const node = document.createElement('div');
        node.className = 'conversation-input-card';
        host.append(node);
        const view = request.unavailable ? null : sgChatMount(request, node, {active: options.active, dropOnDenied: true});
        if (!view) node.textContent = 'An input request linked to this record is unavailable. Ask Ordubashy to check it.';
        cards.set(key, {node, view});
        if (view) options.onAdd?.(view);
      }
      keepOnly(wanted);
      host.hidden = cards.size === 0;
    },
    dispose() {
      keepOnly(new Set());
      host.replaceChildren();
    },
  };
}
// ---- Task context and optional reference readers: read-only views, outside the private message store
function conversationEl(tag, cls, text) { return elt(tag, cls, text); }
function conversationWhen(value) {
  const date = value ? new Date(value) : null;
  return date && !Number.isNaN(date.getTime()) ? date.toLocaleString([], {dateStyle: 'medium', timeStyle: 'short'}) : '';
}
// ref.id is `provider:account:message` with URL-escaped parts; core never chooses an account.
function conversationEmailRef(ref) {
  if (ref?.type !== 'email' || typeof ref.id !== 'string' || /[\r\n]/.test(ref.id)) return null;
  const [provider, ...parts] = ref.id.split(':');
  if (parts.length !== 2 || !/^[a-z][a-z0-9_-]{0,63}$/.test(provider) || !parts.every(part => /^(?:[A-Za-z0-9_.!~*'()-]|%[0-9A-Fa-f]{2})+$/.test(part))) return null;
  try {
    const [account, message] = parts.map(decodeURIComponent);
    return account && message ? {provider, account, message} : null;
  } catch { return null; }
}
const CONVERSATION_REFERENCE_READERS = new Map();
function registerConversationReferenceReader(provider, mount) {
  if (typeof provider !== 'string' || !/^[a-z][a-z0-9_-]{0,63}$/.test(provider) || typeof mount !== 'function' || CONVERSATION_REFERENCE_READERS.has(provider)) {
    throw new Error('Invalid or duplicate conversation reference reader');
  }
  CONVERSATION_REFERENCE_READERS.set(provider, mount);
}
window.registerConversationReferenceReader = registerConversationReferenceReader;
// Each open makes a fresh reader.
function conversationReferenceMount(host, onClose) {
  let reader = null;
  return {
    isOpen: () => !!reader?.isOpen(),
    open(parsed) {
      const mount = CONVERSATION_REFERENCE_READERS.get(parsed.provider);
      if (!mount) return false;
      reader?.dispose();
      reader = mount(host, onClose);
      reader.open(parsed);
      return true;
    },
    close: () => reader?.close(),
    dispose: () => {
      reader?.dispose();
      reader = null;
    },
  };
}
// Mounts collapsed; adapter is the record host's options and callbacks.
function conversationMount(host, source, adapter = {}) {
  if (!host) return;
  const key = conversationKey(source);
  if (host.dataset.conversation === key) {
    host._source = source;
    return host._conversation;
  }
  host._conversation?.dispose?.();
  let expanded = false, disposed = false, view, chat, errorText = '', restoring = false, saved = null, painted = '';
  host.dataset.conversation=key;
  host._source = source;
  const s = conversationState(source);
  const recordSource = {...source, project_slug: source.project,
    project_id: source.project_id ?? adapter.privateSource?.project_id ?? (state.projects || []).find(b => b.slug === source.project)?.id ?? null};
  let ctx = null, ctxError = false, ctxGen = 0, ctxMoreBusy = false, ctxMoreError = false, ctxPages = 0, referenceGeneration = 0;
  let relatedReady = false, relatedPending = false, relatedGeneration = 0, relatedBottom = true, relatedBlocked = false;
  const signoffViews = new Set(), panelId = `conversation-panel-${++conversationMountId}`;
  host.innerHTML = `<button type="button" class="quiet conversation-toggle" aria-label="Comment" aria-expanded="false" aria-controls="${panelId}"><span class="conversation-toggle-icon" aria-hidden="true"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 5.5A2.5 2.5 0 0 1 6.5 3h11A2.5 2.5 0 0 1 20 5.5v7a2.5 2.5 0 0 1-2.5 2.5H11l-4.5 4v-4H6.5A2.5 2.5 0 0 1 4 12.5z"/></svg></span><span class="conversation-unread" data-conversation-unread aria-hidden="true" hidden></span></button><section id="${panelId}" class="conversation-panel" role="region" aria-label="Conversation with Ordubashy" hidden><div class="conversation-reference-reader" hidden></div><div class="conversation-view"></div></section>`;
  const toggle = host.querySelector('.conversation-toggle'), panel = host.querySelector('.conversation-panel'), unreadDot = host.querySelector('[data-conversation-unread]');
  const readerEl = panel.querySelector('.conversation-reference-reader'), viewEl = panel.querySelector('.conversation-view');
  const inputEl = document.createElement('section');
  inputEl.className = 'conversation-inputs';
  inputEl.hidden = true;
  inputEl.setAttribute('aria-label', 'Pending input requests');
  panel.insertBefore(inputEl, viewEl);

  const current = () => !disposed && host.isConnected && host.dataset.conversation === key && host._conversation === view;
  const unique = (items, keyOf) => [...new Map(items.map(item => [keyOf(item), item])).values()];
  const captureScroll = () => { if (expanded && !restoring) saved = chat.getScrollState(); };
  const relayout = (target, before) => {
    restoring = true;
    try {
      before?.();
      chat.layout();
      if (target) chat.setScrollState(target);
    } finally { restoring = false; }
  };
  const paintContext = () => { if (!disposed) paint('preserve'); };
  const inputCards = conversationInputMount(inputEl, {active: () => current() && expanded, onAdd: card => signoffViews.add(card), onRemove: card => signoffViews.delete(card)});
  const referenceReader = conversationReferenceMount(readerEl, () => {
    if (disposed) return;
    viewEl.hidden = false;
    paintContext();
    relayout(saved);
  });
  // an inline composer stays reachable while the feed is collapsed
  let composerHost = null;
  if (adapter.inlineComposer) {
    host.dataset.inlineConversation = 'true';
    composerHost = document.createElement('div');
    composerHost.className = 'conversation-inline-compose';
    host.append(composerHost);
  }
  const composerLabel = adapter.inlineComposer ? 'Leave a comment' : 'Message';
  const placeholder = adapter.inlineComposer ? 'Message Ordubashy…' : 'Message…';
  s.mounts.add(host);
  const sameState = mount => mount.isConnected && mount.dataset.conversation === key;
  const syncDraft = () => {
    for (const mount of [...s.mounts]) {
      if (sameState(mount)) mount._conversation?._setDraft(s.text);
      else s.mounts.delete(mount);
    }
  };
  const syncSending = () => { for (const mount of s.mounts) if (sameState(mount)) mount._conversation?._renderComposer(); };

  function setError(text, again) {
    errorText = text;
    if (!disposed) chat.render({banner: {text, role: 'alert', actions: again ? [{label: 'Try again', run: again}] : []}}, {scroll: 'preserve'});
  }
  const clearError = () => { if (errorText) setError(''); };
  function renderComposer() {
    if (disposed) return;
    const locked = !!s.sending || !!s.submission;
    chat.render({composer: {
      hidden: false, inputDisabled: locked, sendDisabled: !!s.sending, filesDisabled: locked, attachments: s.files.map(item => ({key: item.key, name: item.file.name})),
      sendLabel: s.submission ? 'Retry Send' : 'Send', placeholder, ariaLabel: composerLabel, maxLength: 20000,
    }}, {scroll: 'preserve'});
    // every view says so while a comment's outcome is unknown, also after a reload
    const unknown = !!s.submission && !s.sending;
    if (unknown === (errorText === CONVERSATION_TEXT.unconfirmed)) return;
    if (unknown) setError(CONVERSATION_TEXT.unconfirmed, () => submit());
    else clearError();
  }

  function paint(mode = 'auto') {
    const signature = JSON.stringify([!!s.text, !!s.loaded, s.notes, s.participants, s.before, adapter.related ? s.related : null, s.inputRequests, relatedReady, ctx, ctxError, ctxMoreBusy, ctxMoreError]);
    if (painted === signature && mode === 'auto') return;
    painted = signature;
    inputCards.update(s.inputRequests);
    const entries = conversationTimeline(s, {...adapter, related: adapter.related && relatedReady}, recordSource);
    const earliest = s.before ? s.notes[0]?.created_at : null;
    for (const note of ctx?.notes || []) if (!earliest || note.created_at >= earliest) entries.push(conversationActivityEntry(note));
    entries.sort((a, b) => (a.timestamp || '').localeCompare(b.timestamp || ''));
    const notice = (id, text, action) => ({key: id, speaker: 'notice', text, ...(action && {actions: [action]})});
    // agents' working notes stay one click away
    if (s.allNotes || ctx?.notes_hidden) {
      entries.push(notice('working-notes', s.allNotes ? 'Showing agents’ working notes.' : `${ctx.notes_hidden} working note${ctx.notes_hidden === 1 ? '' : 's'} hidden.`,
        {key: 'working-notes', label: s.allNotes ? 'Show only what is for you' : 'Show all'}));
    }
    if (ctx?.input_request_missing) entries.unshift(notice('input-missing', 'This task was previously marked as needing input without a linked Signoff. Ordubashy needs to check whether a question is still outstanding.'));
    if (ctx?.notes_next_cursor || ctxMoreError) {
      entries.unshift(notice('progress-more', ctxMoreError ? "Couldn't load earlier actions." : '',
        {key: 'progress-more', label: ctxMoreBusy ? 'Loading…' : 'Load earlier actions', disabled: ctxMoreBusy}));
    }
    if (ctxError) entries.unshift(notice('context-error', "Couldn't load task context.", {key: 'context-retry', label: 'Retry'}));
    chat.render({entries, older: {visible: !!s.before, disabled: false}, empty: {text: s.loaded && !entries.length ? 'No messages yet' : ''}}, {scroll: mode});
    if (adapter.inlineComposer) host.querySelectorAll('[title]').forEach(el => el.removeAttribute('title'));
  }
  // the source is unreadable: drop what was read from it and void outstanding context and mail reads
  function dropContext() {
    s.inputRequests = [];
    ctx = null;
    ctxError = ctxMoreBusy = ctxMoreError = false;
    ctxPages = 0;
    ctxGen++;
    relatedGeneration++;
    referenceGeneration++;
    referenceReader.close();
    paintContext();
  }
  async function activityPage(context) {
    const slug = context.project_slug, path = slug ? `/project/${encodeURIComponent(slug)}` : '/root';
    const {task} = coreData(await conversationRequest(post(`${path}/operations/tasks_get`, {
      scope: slug ? 'project' : 'global', task_id: source.id, notes_cursor: context.notes_next_cursor, notes_limit: 10, ...(s.allNotes ? {} : {audience: 'owner'}),
    })));
    if (!task) throw Object.assign(new Error('Task unavailable'), {code: 'not_found'});
    const next = task.notes_next_cursor;
    return {...context, notes: unique([...(context.notes || []), ...(task.notes || [])], note => note.id),
      notes_next_cursor: next === context.notes_next_cursor ? null : next || null};
  }
  async function loadEarlier() {
    if (relatedPending || ctxMoreBusy || !ctx?.notes_next_cursor || !current()) return;
    const gen = ctxGen, stale = () => !current() || gen !== ctxGen;
    ctxMoreBusy = true;
    ctxMoreError = false;
    paintContext();
    try {
      const next = await activityPage(ctx);
      if (stale()) return;
      ctx = next;
      ctxPages++;
    } catch (e) {
      if (stale()) return;
      if (CONVERSATION_GONE.includes(e.code) || e.code === 'record_moved') {
        dropContext();
        void load(false);
        return;
      }
      ctxMoreError = true;
    } finally {
      if (gen === ctxGen) {
        ctxMoreBusy = false;
        paintContext();
      }
    }
  }
  async function openRef(ref) {
    if (ref?.type !== 'email') return adapter.openReference ? adapter.openReference(ref) : taskProgressOpenReference(ref.project_slug ?? source.project, ref);
    const parsed = conversationEmailRef(ref), generation = ++referenceGeneration;
    const stale = () => !current() || generation !== referenceGeneration;
    if (!parsed) return setError('This email reference is unavailable.');
    try { if (typeof extensionsLoad === 'function') await extensionsLoad(); }
    catch {
      if (!stale()) setError('This email reader is unavailable.', () => openRef(ref));
      return;
    }
    if (stale()) return;
    if (!CONVERSATION_REFERENCE_READERS.has(parsed.provider)) return setError('This email reader is unavailable. Install and enable its connector to open it.');
    clearError();
    captureScroll();
    viewEl.hidden = true;
    referenceReader.open(parsed);
    paintContext();
  }
  // reaching the end again after leaving it loads one more related page; a failed one waits for the next refresh
  function maybeLoadRelatedPage() {
    if (!expanded || !current()) return;
    const bottom = chat.isAtBottom(), reached = bottom && !relatedBottom;
    relatedBottom = bottom;
    if (reached && !relatedBlocked && s.relatedOffset != null) void loadRelated(true);
  }
  async function loadRelated(more = false) {
    if (!adapter.related || relatedPending || !current() || !expanded) return;
    if (more && s.relatedOffset == null) return;
    if (!more) relatedBlocked = false;
    relatedPending = true;
    const generation = relatedGeneration, offset = more ? s.relatedOffset : null;
    const stale = () => !current() || generation !== relatedGeneration;
    const read = args => conversationPrivateCall(source, adapter, 'owner_conversation_related', {limit: 50, ...args});
    try {
      let result = await read({...(more ? {offset} : {}), ...(s.allNotes ? {} : {notes_audience: 'owner'})});
      if (stale()) return;
      if (!more) s.inputRequests = result.input_requests || [];
      let context = !more && source.type === 'task' ? result.context : null, contextPages = 0;
      const contextGeneration = more ? ctxGen : ++ctxGen;
      if (!more) ctxMoreBusy = ctxMoreError = false;
      while (context?.notes_next_cursor && contextPages < ctxPages) {
        context = await activityPage(context);
        contextPages++;
        if (stale() || contextGeneration !== ctxGen) return;
      }
      const records = [...((more && s.related) || []), ...(result.items || [])];
      let pages = more ? (s.relatedPages || 1) + 1 : 1;
      // refresh as deep as already opened, so a poll neither drops older rows nor keeps revoked ones
      while (!more && pages < (s.relatedPages || 1) && result.next_offset != null) {
        const next = result.next_offset;
        result = await read({offset: next});
        if (stale()) return;
        records.push(...(result.items || []));
        pages++;
        // a cursor that does not advance ends the paging
        if (result.next_offset != null && result.next_offset <= next) result = {...result, next_offset: null};
      }
      s.related = unique(records, conversationRecordKey);
      s.relatedOffset = more && result.next_offset != null && result.next_offset <= offset ? null : result.next_offset;
      s.relatedPages = pages;
      relatedReady = true;
      if (!more) {
        ctx = context;
        ctxPages = contextPages;
        ctxError = false;
        paintContext();
      }
      paint();
    } catch (e) {
      if (stale()) return;
      s.related = [];
      relatedReady = false;
      s.relatedOffset = null;
      s.relatedPages = 0;
      if (CONVERSATION_GONE.includes(e.code)) dropContext();
      else if (more) relatedBlocked = true;
      else if (source.type === 'task') {
        ctxError = true;
        paintContext();
      }
      paint();
    } finally { relatedPending = false; }
  }
  // only what the server already returned, and only while the owner is looking
  async function acknowledge() {
    const visible = () => expanded && current() && adapter.isVisible?.() !== false;
    if (!visible() || s.marking) return;
    const latest = s.conversation?.latest_sequence || 0;
    if (!latest || latest <= (s.readState?.last_read_sequence || 0)) return;
    s.marking = true;
    try {
      const data = await conversationPrivateCall(source, adapter, 'owner_conversation_mark_read', {sequence: latest}, {idempotency_key: newRequestId()});
      if (!current()) return;
      const read = data?.read_state;
      s.readState = read || {last_read_sequence: latest, unread: false};
      if (typeof replyNotifications !== 'undefined') void replyNotifications.refresh();
      if (!visible()) return;
      // a reply can arrive in between; the server's answer wins
      const unread = read?.unread === true || read?.any_unread === true || Number(read?.last_read_sequence ?? latest) < latest;
      setUnread(unread);
      if (unread) adapter.onUnread?.(latest);
      else adapter.onRead?.(latest);
    } catch {} finally { s.marking = false; }
  }
  async function load(more = false, options = {}) {
    if (!current() || s.loading) return;
    s.loading = true;
    s.loadOwner = view;
    s.refreshAfterSend = false;
    try {
      const result = await conversationPrivateCall(source, adapter, 'owner_conversation_get', {limit: 20, ...(more && s.before ? {before: s.before} : {})});
      if (!current()) return;
      if (errorText === CONVERSATION_TEXT.load) clearError();
      s.conversation = result.conversation || null;
      s.readState = result.read_state || null;
      s.participants = result.participants || s.participants;
      const fetched = result.messages || [];
      s.notes = unique(more ? [...fetched, ...s.notes] : [...s.notes, ...fetched], note => note.id).sort((a, b) => a.sequence != null && b.sequence != null
        ? a.sequence - b.sequence : (a.created_at || '').localeCompare(b.created_at || '') || a.id.localeCompare(b.id));
      if (more || !s.loaded || (!s.before && s.notes.length < (s.conversation?.message_count || 0))) s.before = result.next_before;
      s.loaded = true;
      if (!more && !expanded && s.readState) setUnread(s.readState.unread === true);
      paint(more ? 'prepend' : 'auto');
      void loadRelated();
      for (const mount of s.mounts) if (mount !== host && sameState(mount) && mount._conversation?.isExpanded()) mount._conversation._paint?.();
      if (!more && options.acknowledge) await acknowledge();
    } catch (e) {
      if (!current()) return;
      if (e.code === 'record_moved') adapter.onMoved?.(e);
      if (CONVERSATION_GONE.includes(e.code)) {
        s.notes = [];
        s.related = [];
        relatedReady = false;
        dropContext();
        s.participants = [];
        s.loaded = false;
        s.before = null;
        paint();
        adapter.onUnavailable?.(e);
      }
      setError(CONVERSATION_TEXT.load, () => load(more, options));
    } finally {
      if (s.loadOwner === view) {
        s.loading = false;
        s.loadOwner = null;
      }
      // a send may have finished during this read
      if (current() && s.refreshAfterSend) void load(false);
    }
  }
  async function submit() {
    if (!current() || s.sending || (!s.submission && !s.text.trim() && !s.files.length)) return;
    s.sending = true;
    syncSending();
    clearError();
    let sent = false;
    try {
      const request = s.submission ||= {text: s.text, files: [...s.files], idempotency_key: newRequestId()};
      if (request.body == null) {
        const references = [];
        for (const item of request.files) {
          if (!item.saved) {
            try {
              item.saved = coreData(await conversationRequest(api('/root/thread-attachments', {method: 'POST',
                headers: {'Content-Type': 'application/octet-stream', 'X-File-Name': encodeURIComponent(item.file.name), 'Idempotency-Key': item.key}, body: item.file})));
            } catch (failure) {
              failure.fileName = item.file.name;
              throw failure;
            }
          }
          references.push(item.saved.reference);
        }
        const text = references.length ? [request.text, references.join('\n')].filter(part => part.trim()).join('\n\n') : request.text;
        if (text.length > 20000) throw Object.assign(new Error('Message too long'), {code: 'message_too_long'});
        // from here the comment may arrive whatever the answer, so these words and their key are kept until that is known
        request.body = text;
        conversationKeep(s);
      }
      await conversationPrivateCall(source, adapter, 'owner_conversation_send', {text: request.body}, {idempotency_key: request.idempotency_key});
      const done = new Set(request.files.map(item => item.key));
      s.files = s.files.filter(item => !done.has(item.key));
      s.text = '';
      s.submission = null;
      conversationKeep(s);
      sent = true;
      syncDraft();
    } catch (e) {
      if (s.submission?.body == null) {
        // Nothing was sent: text and files stay editable, and an uploaded file is not uploaded twice.
        s.submission = null;
        if (current()) {
          if (e.fileName) setError(`Couldn't attach ${e.fileName}.${e.code ? ` ${e.message}` : ''}`, () => submit());
          else setError('Shorten your message and send it again.');
        }
      } else if (CONVERSATION_REVIEW.includes(e.code)) {
        s.submission = null;
        conversationKeep(s);
        if (current()) setError(CONVERSATION_TEXT.changed);
      }
    } finally {
      s.sending = false;
      syncSending();
    }
    if (sent) {
      s.refreshAfterSend = true;
      void load(false);
      adapter.onSent?.();
    }
  }
  function setUnread(value) {
    unreadDot.hidden = !value;
    // aria-label replaces the subtree, so the state belongs in the name
    toggle.setAttribute('aria-label', value ? 'Comment, unread private reply' : 'Comment');
  }
  function expand(value, notify = true) {
    if (disposed) return;
    if (!value) captureScroll();
    expanded = value;
    panel.hidden = !value;
    toggle.setAttribute('aria-expanded', String(value));
    if (notify) adapter.onToggle?.(value);
    if (!value) return;
    // opening re-lays the feed at the top, so the closed position is put back
    relayout(saved, () => { if (s.loaded) paint(); });
    void load(false, {acknowledge: true});
  }
  toggle.onclick = () => expand(!expanded);

  chat = mountChatView(viewEl, {
    logLabel: 'Conversation', composerLabel, placeholder, maxLength: 20000, recordReferences: true,
    onFilePreview: ref => agentFilePreviewOpen(ref),
    sourceTitle: adapter.sourceTitle, sourceKey: key,
    // the banner stays visible beside a collapsed inline composer
    ...(composerHost ? {composerHost, bannerHost: composerHost} : {}),
    onDraft: text => {
      if (!current()) return;
      s.text = text;
      conversationKeep(s);
      syncDraft();
    },
    onSubmit: () => { void submit(); },
    // files are uploaded on send and go as references
    ...((adapter.attachments ?? source.type === 'task') ? {
      onFiles: files => {
        if (!current() || s.sending || s.submission || !files.length) return;
        if (s.files.length + files.length > 10 || files.some(file => file.size > 25 * 1024 * 1024)) {
          setError('Choose up to 10 files, each 25 MB or smaller.');
          return;
        }
        s.files.push(...files.map(file => ({key: newRequestId(), file})));
        clearError();
        syncSending();
      },
      onAttachmentRemove: id => {
        if (s.sending || s.submission) return;
        s.files = s.files.filter(item => item.key !== id);
        clearError();
        syncSending();
      },
    } : {}),
    onOlder: () => { void load(true); },
    onViewportChange: () => {
      captureScroll();
      maybeLoadRelatedPage();
    },
    mountSignoff: (ref, signoffHost) => {
      const card = sgChatMount(ref, signoffHost, {active: current, dropOnDenied: true});
      if (!card) return null;
      signoffViews.add(card);
      return {dispose: () => {
        signoffViews.delete(card);
        card.dispose();
      }};
    },
    onTask: adapter.openReference ? ref => adapter.openReference(ref) : null,
    onReference: ref => ref ? openRef(ref) : undefined,
    onEntryAction: action => {
      if (action === 'progress-more') void loadEarlier();
      else if (action === 'working-notes') {
        // rereads the Task's notes from the start
        s.allNotes = !s.allNotes;
        ctxPages = 0;
        void loadRelated();
      } else if (action === 'context-retry') void loadRelated();
    },
  });
  chat.setDraft(s.text);
  view = host._conversation = {
    // revalidates a collapsed Chat too, so a denied source reaches the host
    refresh: (options = {}) => {
      if (expanded) for (const card of signoffViews) void card.refresh();
      return load(false, options);
    },
    isExpanded: () => expanded,
    expand: () => expand(true),
    collapse: () => expand(false),
    canLeave: () => !s.sending && ![...signoffViews].some(card => card.hasUnsaved() || card.hasPendingWrite()),
    say: (text, options) => chat.say(text, options),
    dispose: () => {
      if (disposed) return;
      disposed = true;
      expanded = false;
      s.mounts.delete(host);
      if (s.loadOwner === view) {
        s.loading = false;
        s.loadOwner = null;
      }
      referenceReader.dispose();
      inputCards.dispose();
      chat.dispose();
      toggle.onclick = null;
      if (host._conversation === view) {
        delete host._conversation;
        delete host.dataset.conversation;
      }
      toggle.remove();
      host.replaceChildren();
    },
    get state() { return s; },
    _paint: paint,
    _setDraft: text => chat.setDraft(text),
    _renderComposer: renderComposer,
  };
  renderComposer();
  syncSending();
  // Focus mounts every card up front, so mounting must not open it or acknowledge a read
  expand(false, false);
  return host._conversation;
}
