// Classic script with one global. Checks cut pieces out of this text and run them alone: keep declaration order and indentation.
const attentionQueue = (() => {
  const mounts = new Set(), lists = new Set(), signoffMounts = new Map();
  const acknowledged = new Set(), pendingDiscards = new Set(), pendingUnread = new Set(), resolved = new Set(), notSaved = new Set(), left = new Map();
  const factsCache = new Map(), factsBusy = new Set(), rowBusy = new Set(), rowErrors = new Map(), calendarNotified = new Set();
  let queueRows = [], items = [], discardedKeys = new Set(), queueOkAt = 0, queueError = '', loading = false;
  let timer, loadPromise = null, loadAgain = false, generation = 0, saving = 0, refreshAfterSave = false, writes = Promise.resolve();
  let signoffs = [], dueReminders = [], calendarRows = [], calendarCalendars = [], calendarLoaded = false, calendarNotifyStarted = false;
  let recoveryCount = 0, recoveryGeneration = 0, selected = null, minuteTimer, rememberedText = '';

  const flag = (on, text) => on ? text : '';
  const present = (parts, separator) => parts.filter(Boolean).join(separator);
  const watched = () => mounts.size || signoffMounts.size;
  const openFailed = at => e => say(e?.message || 'This could not be opened.', {at, error: true});

  // localStorage keeps only what the chips draw; they show dimmed and inert until the first real read.
  const rememberedKey = 'qorqbot-signoffs-remembered:' + (typeof location !== 'undefined' ? location.origin : '');
  const slim = s => ({id: s.id, title: s.title, state: s.state, operation_name: s.operation_name, category: s.category, to_read: s.to_read,
    asks: s.asks, request_key: s.request_key, input: s.input?.kind ? {kind: s.input.kind} : undefined,
    platform: s.platform?.submission?.tool ? {submission: {tool: s.platform.submission.tool}} : undefined,
    proposal_revision: s.proposal_revision, payload_hash: s.payload_hash, status_revision: s.status_revision,
    review_project_id: s.review_project_id, created_at: s.created_at,
    attention: {blocking: !!s.attention?.blocking, snoozed_until: s.attention?.snoozed_until}});
  try {
    const rows = JSON.parse(localStorage.getItem(rememberedKey) || 'null')?.rows;
    if (Array.isArray(rows)) signoffs = rows.filter(row => row && typeof row.id === 'string' && row.state === 'pending').slice(0, 100);
  } catch {}
  let signoffsRemembered = signoffs.length > 0;
  function remember() {
    try {
      const text = JSON.stringify({rows: signoffs.map(slim)});
      if (text === rememberedText) return;
      localStorage.setItem(rememberedKey, text);
      rememberedText = text;
    } catch {}
  }
  function forgetSignoffs() {
    left.clear(); notSaved.clear(); rememberedText = '';
    try { localStorage.removeItem(rememberedKey); } catch {}
    if (typeof sgForget === 'function') sgForget();
  }

  async function refreshReminderRecovery() {
    const request = ++recoveryGeneration;
    recoveryCount = 0; paintSignoffs();
    try {
      const owner = await remVerifiedOwner();
      if (request === recoveryGeneration) recoveryCount = [...remAttempts.values()].filter(a => a.owner === owner).length;
    } catch {}
    if (request === recoveryGeneration) paintSignoffs();
  }

  const KINDS = {approval: ['Signoffs', 'Signoff'], calendar: ['Calendar events', 'Calendar event'], request: ['Requests', 'Request'], preference: ['Preferences', 'Preference'],
    browser: ['Browser actions', 'Browser action'], message: ['Messages', 'Message'], email: ['Emails', 'Email'], learning: ['Learning', 'Learning'],
    read: ['To read', 'To read'], question: ['Questions', 'Question'], session: ['Sessions', 'Session'], reminders: ['Reminders']};
  const groupKinds = Object.keys(KINDS).filter(kind => kind !== 'reminders');
  const dueTime = r => Date.parse(r.due_at || r.at) || 0;
  const createdTime = s => Date.parse(s?.created_at) || 0;
  const versionKey = s => `${s.id}:${s.proposal_revision}:${s.payload_hash}`;
  const signoffKey = s => `signoff:${versionKey(s)}`;
  const reminderKey = r => `reminder:${r.reminder_id}:${r.occurrence_id}:${r.revision}`;
  const entryKey = entry => `${entry.kind}:${entry.id}`;
  const listEntry = (group, item) => group === 'reminders' ? {kind: 'reminder', id: item.reminder_id, item} : {kind: 'signoff', id: item.id, item};
  const occurrenceKey = ({kind, id, item}) => kind === 'signoff' ? signoffKey(item) : `${kind}:${id}:${item.occurrence_id}`;
  const unresolved = entry => !resolved.has(occurrenceKey(entry));
  const isFiling = s => s.operation_name === 'timeline_file';
  const isBlocking = s => s?.state === 'pending' && !!s.attention?.blocking;

  // A filter that throws hides the row; a snoozed Signoff is hidden until its time (the minute repaint brings it back).
  function shownSignoffs(host) {
    const filter = signoffMounts.get(host)?.filter;
    return signoffs.filter(s => {
      if (Date.parse(s.attention?.snoozed_until || '') > Date.now()) return false;
      try { return !filter || !!filter(s); } catch { return false; }
    });
  }
  const groupList = (kind, host) => shownSignoffs(host).filter(s => signoffKind(s) === kind).sort((a, b) => Date.parse(a.created_at) - Date.parse(b.created_at) || 0);
  const listItems = (group, host) => group === 'reminders' ? [...dueReminders].sort((a, b) => dueTime(a) - dueTime(b)) : groupList(group, host);
  const entries = host => [
    // a filtered queue shows no reminders
    ...(signoffMounts.get(host)?.filter ? [] : listItems('reminders').map(item => listEntry('reminders', item))),
    ...shownSignoffs(host).sort((a, b) => toRead(a) - toRead(b)).map(item => listEntry('signoff', item)),
  ];

  const CHIP_SELECTOR = '[data-signoff-key],[data-reminder-group],[data-signoff-group]';
  const chipKey = ({dataset}) => dataset.reminderGroup ? 'group:reminders' : dataset.signoffGroup ? `group:${dataset.signoffGroup}` : `signoff:${dataset.signoffKey}`;
  function chipCurrent(chip, host) {
    if (selected?.host !== host) return false;
    const group = chip.dataset.reminderGroup ? 'reminders' : chip.dataset.signoffGroup;
    if (!group) return selected.key === chipKey(chip);
    if (selected.kind === 'list') return selected.group === group;
    const {kind, item} = selected.entry;
    return group === 'reminders' ? kind === 'reminder' : kind === 'signoff' && signoffKind(item) === group;
  }
  function paintSelection() {
    for (const host of signoffMounts.keys()) for (const chip of host.querySelectorAll?.(CHIP_SELECTOR) || [])
      if (chipCurrent(chip, host)) chip.setAttribute('aria-current', 'true');
      else chip.removeAttribute('aria-current');
  }
  function select(next) { selected = next; paintSelection(); }
  const clearSelection = session => { if (selected === session) select(null); };
  const revert = (session, previous) => { if (selected === session) select(previous?.handle?.isCurrent?.() ? previous : null); };
  const listShowing = (group, host) => selected?.kind === 'list' && selected.group === group && selected.host === host && selected.handle?.isCurrent?.();

  // The next reminder or filing after order[index], wrapping; group kinds step within their own list (followUp).
  function stepTo(order, index, without, host) {
    const open = new Map(entries(host).filter(e => entryKey(e) !== without && (e.kind !== 'signoff' || !groupKinds.includes(signoffKind(e.item))))
      .map(e => [entryKey(e), e]));
    const found = [...order.slice(index + 1), ...order.slice(0, index)].find(key => open.has(key));
    return found ? open.get(found) : open.values().next().value;
  }
  // The most recent item no newer than the closed one, else the newest left.
  function followUp(group, closed, host) {
    const time = group === 'reminders' ? dueTime : createdTime, idOf = x => x.id ?? x.reminder_id;
    const rest = listItems(group, host).filter(x => idOf(x) !== idOf(closed)).sort((a, b) => time(b) - time(a));
    const item = rest.find(x => time(x) <= time(closed)) || rest[0];
    return item && listEntry(group, item);
  }
  async function finishEntry(session, snoozedUntil) {
    if (session.resolved) return;
    session.resolved = true;
    const {entry, host} = session, reminder = entry.kind === 'reminder';
    const now = entries(host).map(entryKey), order = now.includes(session.key) ? now : session.order;
    const index = order.indexOf(session.key), kind = reminder ? null : signoffKind(entry.item);
    if (snoozedUntil) signoffs = signoffs.map(s => s.id === entry.id ? {...s, attention: {...s.attention, snoozed_until: snoozedUntil}} : s);
    else {
      resolved.add(occurrenceKey(entry));
      if (!reminder) {
        const at = signoffs.findIndex(s => s.id === entry.id);
        if (at >= 0) {
          left.set(entry.id, {item: signoffs[at], index: at});
          if (left.size > 100) left.delete(left.keys().next().value);
        }
        notSaved.delete(entry.id);
      }
    }
    dueReminders = dueReminders.filter(item => unresolved(listEntry('reminders', item)));
    signoffs = signoffs.filter(item => unresolved(listEntry('signoff', item)));
    paintSignoffs();
    await session.opening;
    // a late completion never takes over another selection, a closed surface or a hidden tab
    if (selected === session && host.isConnected && session.handle?.isCurrent?.() && !document.hidden) {
      await session.handle.close();
      if (!session.handle.isCurrent() && (!selected || selected === session)) {
        clearSelection(session);
        const group = reminder ? 'reminders' : groupKinds.includes(kind) ? kind : undefined;
        const next = group ? followUp(group, entry.item, host) : stepTo(order, index, undefined, host);
        if (next) await selectEntry(next, host, group);
      }
    }
    // a reminder resolves without a change event, so its sources are read here
    if (reminder) { void refreshSignoffs(false, ['reminders']); void refresh(); }
  }

  const whenIdle = fn => typeof requestIdleCallback === 'function' ? requestIdleCallback(fn) : setTimeout(fn, 0);
  // Caches the Signoff that would open next, once the browser is idle.
  function readAhead(session) {
    if (session.readAhead || session.resolved || typeof sgPrefetch !== 'function') return;
    session.readAhead = true;
    whenIdle(() => {
      const {entry, host, order, key} = session;
      if (selected !== session || session.resolved || entry.kind !== 'signoff') return;
      const kind = signoffKind(entry.item);
      const next = groupKinds.includes(kind) ? followUp(kind, entry.item, host) : stepTo(order, order.indexOf(key), key, host);
      if (next?.kind === 'signoff') sgPrefetch('scope:global', next.id, next.item.review_project_id ?? null);
    });
  }
  // The open card may move on to a replacement of its Signoff.
  function follow(session, item) {
    if (session.resolved || !item) return;
    const next = listEntry('signoff', item);
    if (occurrenceKey(next) === occurrenceKey(session.entry)) return;
    const {entry, key: oldKey} = session, at = signoffs.findIndex(s => s.id === entry.id);
    resolved.add(occurrenceKey(entry));
    signoffs = signoffs.filter(s => s.id !== entry.id && s.id !== item.id);
    session.entry = next;
    session.key = entryKey(next);
    session.order = session.order.map(key => key === oldKey ? session.key : key);
    if (item.state === 'pending') signoffs.splice(at < 0 ? signoffs.length : at, 0, item);
    paintSignoffs();
  }

  const recipientKinds = ['message', 'email'], previewKinds = ['approval', 'preference', 'calendar'], rowOperations = new Set(['sessions_start', 'schedules_session_set']);
  const oneLine = v => typeof v === 'string' ? v.replace(/\s+/g, ' ').trim() : '';
  const namesOf = v => [].concat(v || []).map(x => oneLine(x?.filename || x?.name || x)).filter(Boolean);
  const labelled = (name, values) => values.length ? `${name}: ${values.join(', ')}` : '';
  function hoverText(v) {
    const text = typeof v === 'string' ? v.trim() : '';
    return text.length > 600 ? `${text.slice(0, 600)}… (${text.length - 600} more characters: open the row)` : text;
  }
  // compact age: Just now, 5m ago, 3h ago, 2d ago
  function queueAge(at) {
    const time = Date.parse(at);
    if (!Number.isFinite(time)) return '';
    const minutes = Math.max(0, Math.floor((Date.now() - time) / 60000));
    if (minutes < 1) return 'Just now';
    return minutes < 60 ? `${minutes}m ago` : minutes < 1440 ? `${Math.floor(minutes / 60)}h ago` : `${Math.floor(minutes / 1440)}d ago`;
  }
  // What a row shows of a Signoff's preview. `key` is the version read; `ok` means all that is decisive shows, so it may offer Approve.
  function rowFacts(s, kind) {
    const preview = s.preview || {}, operation = s.operation_name;
    const facts = {key: versionKey(s), to: '', files: '', marks: '', said: '', hover: '', ok: false};
    const effects = (preview.effects || []).map(e => typeof e === 'string' ? e : e?.description).filter(e => typeof e === 'string');
    const effect = head => effects.find(e => e.startsWith(head))?.slice(head.length) || '';
    const tagged = head => effect(head) && head + effect(head);
    const fields = new Map((preview.changes || []).filter(c => c?.kind === 'structured' && c.resource?.resource_type !== 'jobs')
      .flatMap(c => c.fields || []).map(f => [f.path, f.after]));
    // only here: a preview that can't be read gets no Approve button
    if (previewKinds.includes(kind))
      return {...facts, hover: hoverText(preview.rationale), ok: typeof sgCompletePreview === 'function' && sgCompletePreview(s)};
    if (rowOperations.has(operation)) {
      const tasks = namesOf(fields.get('tasks') ?? fields.get('task')).map(task => task.replace(/^\S+ · /, ''));
      const workflow = oneLine(fields.get('workflow')), brief = fields.get('brief'), inputs = fields.get('arguments');
      const what = effect('What: ') || present([...tasks, workflow && `Workflow ${workflow}`, oneLine(brief)], ' · ');
      return {...facts, ok: !!what, said: present([oneLine(what), effect('When: ')], ' · ').slice(0, 200),
        hover: present([hoverText(effect('What: ') || brief), labelled('Tasks', tasks), workflow && `Workflow: ${workflow}`,
          inputs && `Inputs: ${hoverText(JSON.stringify(inputs))}`, labelled('Toolkits', namesOf(fields.get('toolkits'))),
          tagged('Toolkits: '), tagged('When: '), tagged('Change: ')], '\n')};
    }
    const platform = s.category === 'platform_action', submission = s.platform?.submission;
    const value = platform ? name => (submission?.payload || {})[name] : name => fields.get(name);
    // a forward also sends the files of the forwarded message
    const source = /_forward$/.test(operation || '') || fields.get('forward_message_id') || effects.some(e => e.startsWith('Forward source message '))
      ? effect('Source attachments: ') : 'None';
    const [to, cc, bcc] = ['to', 'cc', 'bcc'].map(name => namesOf(value(name)));
    const files = [...['file_name', 'attachments', 'media'].flatMap(name => namesOf(value(name))), ...(source === 'None' ? [] : source.split(', ').filter(Boolean))];
    const at = platform ? submission?.not_before : preview.not_before;
    const later = Date.parse(at) > Date.now() && typeof sgSendTime === 'function' ? `Goes out ${sgSendTime(at)}` : '';
    const subject = oneLine(value('subject')), body = value('text') ?? value('body') ?? value('message') ?? value('caption');
    const id = oneLine(value('chat_id') || value('conversation_id'));
    const who = (typeof sgSignoffRecipient === 'function' && sgSignoffRecipient(s)) || (typeof sgAddressRecipient === 'function' && sgAddressRecipient(to)) || '';
    const copies = [labelled('Cc', cc), labelled('Bcc', bcc)];
    facts.to = who;
    facts.files = files.length ? labelled(files.length > 1 ? `${files.length} files` : 'File', files) : '';
    facts.marks = present([!who && id && `To: ${id}`, ...copies, later], ' · ');
    facts.said = present([subject, oneLine(body)], ' — ').slice(0, 200);
    if (facts.files || facts.marks || facts.said)
      facts.hover = present([labelled('To', to.length ? to : [...new Set([who, id].filter(Boolean))]), ...copies,
        subject && `Subject: ${subject}`, hoverText(body), labelled('Files', files), later], '\n');
    const renderer = window.signoffMessageRenderer?.(operation);
    const whole = platform ? typeof sgPlatformComplete === 'function' && sgPlatformComplete(s)
      : !renderer?.preview || renderer.preview(preview, effects, operation)?.ok === true;
    facts.ok = whole && !!(who || id) && !!(facts.said || files.length);
    return facts;
  }
  // null when the Signoff's project is unknown to this page
  function signoffBase({review_project_id: id}) {
    if (id == null) return '/root/signoffs';
    const slug = (typeof state !== 'undefined' && state?.projects || []).find(p => p.id === id || p.project_id === id)?.slug;
    return slug ? `/project/${encodeURIComponent(slug)}/signoffs` : null;
  }
  const rowReads = (kind, s) => s.category !== 'input_request'
    && (previewKinds.includes(kind) || recipientKinds.includes(kind) || rowOperations.has(s.operation_name));
  // previews are read once per version, at most four at a time
  function fetchFacts({group, host}) {
    if (typeof sgReadSignoff !== 'function') return;
    for (const s of groupList(group, host)) {
      if (factsBusy.size >= 4) break;
      const key = versionKey(s);
      if (!rowReads(group, s) || factsCache.has(key) || factsBusy.has(key)) continue;
      const base = signoffBase(s);
      if (base == null) { factsCache.set(key, null); continue; }
      factsBusy.add(key);
      Promise.resolve().then(() => sgReadSignoff(base, s.id)).then(read => rowFacts(read, group)).catch(() => null).then(facts => {
        factsCache.set(key, facts);
        factsBusy.delete(key);
        if (selected?.kind === 'list') paintList(selected);
      });
    }
  }

  const choiceOf = c => typeof c?.id === 'string' && typeof c.label === 'string' && c.label.trim() ? {id: c.id, label: c.label.trim()} : null;
  // What a row's button can answer with nothing typed: a question's first choice (Approve for an Approve/Reject pair), or a draft as it is.
  function rowAnswer(kind, s) {
    const form = s?.input;
    if (!form || s.state !== 'pending' || form.notes_required) return null;
    if (kind === 'question') {
      const {choices, selection_mode: mode} = form;
      if (s.category !== 'input_request' || !['question', 'request'].includes(form.kind) || 'schema_version' in form || 'questions' in form
        || !['single', 'multiple'].includes(mode) || !Array.isArray(choices) || !choices.length) return null;
      return mode === 'single' && choices.length === 2 && choices.map(c => c?.id).sort().join() === 'approve,reject'
        ? {id: 'approve', label: 'Approve'} : choiceOf(choices[0]);
    }
    if (kind !== 'approval' || typeof sgIsDraftReview !== 'function' || !sgIsDraftReview(s) || !Array.isArray(form.draft_fields)
      || !form.draft_fields.length || sgDraftProblem(s, sgDraftValues(s), true)) return null;
    const choice = form.selection_required ? choiceOf(form.choices?.[0]) : {id: '', label: 'Approve'};
    return choice && {...choice, draft: true};
  }
  // The button a Signoff row offers, or ''.
  function rowAction(kind, s) {
    if (s.state === 'pending') {
      if (rowReads(kind, s) && factsCache.get(versionKey(s))?.ok) return 'approve';
      if (kind === 'read' && s.category === 'input_request' && s.input?.kind === 'acknowledge') return 'acknowledge';
    }
    return rowAnswer(kind, s) ? 'answer' : '';
  }

  const span = (part, text) => `<span class="focus-queue-${part}">${esc(text)}</span>`;
  const some = (part, text) => text ? span(part, text) : '';
  const stateAttrs = (blocking, unsaved) => flag(blocking, ' data-blocking="true"') + flag(unsaved, ' data-not-saved="true"');
  const stateWords = (separator, blocking, unread, unsaved) =>
    [blocking && 'Blocking', unread && 'Unread', unsaved && 'Not saved'].map(word => word ? separator + word : '').join('');
  // why the last answer from this row was refused
  const rowError = id => rowErrors.has(id) ? `<p class="focus-queue-error" role="alert">${esc(rowErrors.get(id))}</p>` : '';
  const rowButton = (id, unread, attrs, label, title, body) => `<button type="button" class="focus-queue-row" data-queue-id="${esc(id)}" data-unread="${unread}"${attrs} aria-label="${esc(label)}"${title ? ` title="${esc(title)}"` : ''}>${body}${flag(unread, '<span class="focus-queue-dot" aria-hidden="true"></span>')}</button>`;
  function rowItem(id, row, css, attrs, label, content) {
    const busy = rowBusy.has(id);
    return `<div class="focus-queue-item" data-approvable="true"${flag(busy, ' data-busy="true"')}>${row}<button type="button" class="focus-queue-approve${css}" data-approve-id="${esc(id)}" ${attrs} aria-label="${esc(label)}"${flag(busy, ' disabled')}>${content}</button></div>${rowError(id)}`;
  }
  function queueRow(kind, s, name) {
    const title = name?.(s.id) || s.title || 'Signoff', age = queueAge(s.created_at), unread = signoffUnread(s.id);
    const blocking = isBlocking(s), unsaved = notSaved.has(s.id), answer = rowAnswer(kind, s), why = s.input?.explanation;
    const facts = answer?.draft ? {hover: hoverText(why)}
      : answer?.label === 'Approve' && why ? {said: oneLine(why).slice(0, 200), hover: hoverText(why)}
      : factsCache.get(versionKey(s));
    const to = facts?.to || '', shown = [facts?.files, facts?.marks, facts?.said].filter(Boolean);
    const heading = span('title', to || title), below = some('marks', facts?.marks) + some('said', facts?.said);
    const text = shown.length
      ? `<span class="focus-queue-text"><span class="focus-queue-head">${heading}${some('files', facts.files)}</span>${below && `<span class="focus-queue-line">${below}</span>`}</span>`
      : heading;
    const row = rowButton(s.id, unread, stateAttrs(blocking, unsaved),
      `${KINDS[kind][1]}${flag(to, ` to ${to}`)}: ${title}${flag(shown.length, `, ${shown.join(', ')}`)}${flag(age, `, ${age}`)}${stateWords(', ', blocking, unread, unsaved)}`,
      facts?.hover ? `${title}\n${facts.hover}` : flag(recipientKinds.includes(kind), title),
      `${signoffIcon(s)}${text}${span('meta', age)}${flag(unsaved, '<span class="focus-queue-notsaved">Not saved</span>')}`);
    const action = rowAction(kind, s);
    if (!action || unsaved) return row + rowError(s.id);
    const busy = rowBusy.has(s.id), replying = action === 'answer';
    const plain = answer?.id === 'approve' || !!answer?.draft && !answer.id;
    const [idle, working] = {approve: ['Approve', 'Approving…'], acknowledge: ['Acknowledge', 'Acknowledging…'], answer: [answer?.label, 'Answering…']}[action];
    // on touch screens the button always shows, so css hides focus-queue-answer there
    return rowItem(s.id, row, flag(replying && !plain, ' focus-queue-answer'),
      `data-row-action="${action}"${replying ? ` data-choice-id="${esc(answer.id)}" title="${esc(answer.label)}"` : ''} data-seen="${esc(action === 'approve' ? facts.key : versionKey(s))}"`,
      `${!replying ? idle : answer.draft && plain ? 'Approve' : `Answer ${answer.label}`}: ${to || title}`,
      replying && !busy ? `<span class="focus-queue-answer-name">${esc(answer.label)}</span>` : esc(busy ? working : idle));
  }
  function reminderRow(r) {
    const id = r.reminder_id, age = queueAge(r.due_at || r.at), unread = reminderUnread(r);
    const row = rowButton(id, unread, '', `Reminder: ${r.text}${flag(age, `, due ${age}`)}${flag(unread, ', Unread')}`, '',
      `<span class="attention-signoff" aria-hidden="true">${reminderIcon}</span>${span('title', r.text)}${span('meta', age)}`);
    return rowItem(id, row, '', 'data-row-action="done"', `Done: ${r.text}`, rowBusy.has(id) ? 'Done…' : 'Done');
  }

  function rowStart(ls, id) { rowErrors.delete(id); rowBusy.add(id); paintList(ls); }
  async function dismissRow(id, ls) {
    const reminder = dueReminders.find(r => r.reminder_id === id);
    if (!reminder || rowBusy.has(id)) return;
    rowStart(ls, id);
    try { await remindersDismissDue(reminder); }
    catch (e) { rowErrors.set(id, e.message || 'Could not mark the reminder done.'); }
    finally { rowBusy.delete(id); paintList(ls); }
  }
  // `seen` is the version the row was built from: when the current one differs nothing is sent and its card opens instead.
  async function decideRow(ls, id, action, choiceId, seen) {
    const {group, host} = ls, s = groupList(group, host).find(x => x.id === id);
    if (!s || rowBusy.has(id) || (action === 'answer' ? rowAnswer(group, s)?.id !== choiceId : rowAction(group, s) !== action)) return;
    let changed;
    rowStart(ls, id);
    try {
      const base = signoffBase(s);
      if (base == null || typeof sgReadSignoff !== 'function') throw new Error(`Could not ${action} from the list.`);
      let read = await sgReadSignoff(base, id);
      for (let hops = 0; hops < 8 && read.superseded_by_id; hops++) read = await sgReadSignoff(base, read.superseded_by_id);
      if (read.state !== 'pending' || read.superseded_by_id) throw new Error('Already decided elsewhere.');
      if (versionKey(read) !== seen) changed = read;
      else {
        const body = {proposal_revision: read.proposal_revision, payload_hash: read.payload_hash, expected_status_revision: read.status_revision, idempotency_key: newRequestId()};
        if (action === 'approve') body.feedback = null;
        else if (action === 'answer') {
          const answer = rowAnswer(group, read);
          if (!answer) throw new Error('Answer it on its card.');
          Object.assign(body, {notes: '', selected_choices: [choiceId]},
            answer.draft && {selected_choices: choiceId ? [choiceId] : [], draft_values: {...sgDraftValues(read)}, draft_answer: 'approve'});
        }
        const data = coreData(await post(`${base}/${encodeURIComponent(read.id)}/${action === 'approve' ? 'approve' : 'respond'}`, body));
        if (data.signoff?.id !== read.id) throw new Error('The decision response could not be verified.');
        if (typeof storeLocalChange === 'function') storeLocalChange('signoffs', read.review_project_id ?? null);
      }
    } catch (e) {
      rowErrors.set(id, e.message || `Could not ${action}.`);
    } finally {
      rowBusy.delete(id);
      void refreshSignoffs(true);
      paintList(ls);
    }
    if (!changed) return;
    say('This changed since the list showed it. Check it on its card.', {at: host});
    if (selected === ls && ls.handle?.isCurrent?.()) await selectEntry(listEntry(group, changed), host, group);
  }
  const listTitle = (group, count) => `${KINDS[group][0]} · ${count}`;
  function paintList(ls) {
    const {group, host, box, handle} = ls;
    if (!handle?.isCurrent?.()) return;
    const list = listItems(group, host);
    if (!list.length) { void handle.close(); return; }
    const ids = new Set(list.map(item => listEntry(group, item).id));
    for (const id of rowErrors.keys()) if (!ids.has(id)) rowErrors.delete(id);
    handle.setTitle(listTitle(group, list.length));
    const name = signoffMounts.get(host)?.name;
    const html = `<div class="focus-queue-list">${list.map(item => group === 'reminders' ? reminderRow(item) : queueRow(group, item, name)).join('')}</div>`;
    fetchFacts(ls);
    if (ls.html === html) return;
    const focused = document.activeElement, id = box.contains?.(focused) ? focused?.dataset?.queueId : null;
    box.innerHTML = ls.html = html;
    if (id) [...(box.querySelectorAll?.('[data-queue-id]') || [])].find(row => row.dataset.queueId === id)?.focus({preventScroll: true});
  }
  // The list behind a queue chip is a Focus surface, repainted by paintSignoffs.
  async function openList(group, host) {
    if (listShowing(group, host)) return;
    const {length} = listItems(group, host);
    if (!length) return;
    const previous = selected, ls = {kind: 'list', group, host, key: `list:${group}`, handle: null, box: null};
    select(ls);
    const mountList = (box, session) => {
      ls.box = box;
      ls.handle = session;
      const rowEntry = event => {
        const row = event.target.closest?.('[data-queue-id]');
        return row && listItems(group, host).map(item => listEntry(group, item)).find(e => e.id === row.dataset.queueId);
      };
      box.addEventListener('click', event => {
        const pressed = event.target.closest?.('[data-approve-id]');
        if (pressed) {
          const {approveId, rowAction: action = 'approve', choiceId = '', seen = ''} = pressed.dataset;
          if (action === 'done') dismissRow(approveId, ls);
          else void decideRow(ls, approveId, action, choiceId, seen);
          return;
        }
        const entry = rowEntry(event);
        if (entry) void selectEntry(entry, host, group);
      });
      // right-click: dismisses a reminder, toggles a Signoff read/unread
      box.addEventListener('contextmenu', event => {
        const entry = rowEntry(event);
        if (!entry) return;
        event.preventDefault();
        if (entry.kind === 'reminder') dismissRow(entry.id, ls);
        else toggleRead([entry.item]);
      });
      session.onDispose(() => clearSelection(ls));
      paintList(ls);
      if (typeof sgPrefetch === 'function') whenIdle(() => {
        const current = () => selected === ls && session.isCurrent?.();
        if (current()) for (const s of groupList(group, host).slice(0, 3)) sgPrefetch('scope:global', s.id, s.review_project_id ?? null, current);
      });
    };
    try {
      if (!await window.focusExpansion.open({title: listTitle(group, length), mount: mountList})) revert(ls, previous);
    } catch (e) { revert(ls, previous); openFailed(host)(e); }
  }

  async function openEntry(session, hooks) {
    const {entry: {kind, item}, host} = session, opener = signoffMounts.get(host)?.opener;
    if (kind === 'reminder') return remindersOpenDetail(item, {onClose: hooks.onClose, onChange: (next, operation) => {
      if (next && (next.state !== 'due' || next.occurrence_id !== item.occurrence_id)) hooks.onResolved();
      if (operation !== 'schedules_get') void refreshSignoffs(false, ['reminders']);
    }});
    const {id, title, category, review_scope, status_revision, proposal_revision, payload_hash, review_project_id = null} = item;
    if (opener) return opener({type: 'signoff', id, title, label: title, review_project_id, project_id: review_project_id, category, review_scope, status_revision}, hooks);
    const current = () => session.entry.item;
    return sgFocusOpen(title || 'Signoff', {workspace: () => 'scope:global', global: true, category,
      item: () => ({id: session.entry.id, projectId: current().review_project_id, statusRevision: current().status_revision, row: current()}),
      onResolved: hooks.onResolved, onSelectedItem: hooks.onSelectedItem,
      ...(proposal_revision != null && payload_hash ? {expectedBinding: {signoff_id: id, proposal_revision, payload_hash, actionable: item.actionable !== false}} : {})},
      () => { hooks.onClose(); });
  }
  // A header button back to the list; it takes Close's place (css/agent-focus.css), so with an empty list it closes.
  function addBack(handle, group, host) {
    const back = document.createElement('button'), title = KINDS[group][0];
    back.type = 'button';
    back.className = 'focus-queue-back';
    back.setAttribute('aria-label', `Back to ${title}`);
    back.innerHTML = `<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m15 5-7 7 7 7"/></svg><span>${esc(title)}</span>`;
    back.addEventListener('click', () => {
      if (listItems(group, host).length) void openList(group, host);
      else void handle.close?.();
    });
    const focused = document.activeElement?.matches?.('.agfocus-close');
    handle.addHeaderAction(back);
    if (focused) back.focus({preventScroll: true});
  }
  // `fromList` is the group whose list opened the entry: deciding returns to it.
  async function selectEntry(entry, host, fromList) {
    if (selected?.host === host && selected.key === entryKey(entry) && selected.handle?.isCurrent?.()) return;
    const previous = selected, session = {entry, host, key: entryKey(entry), order: entries(host).map(entryKey), handle: null};
    select(session);
    const hooks = {
      onClose: () => clearSelection(session),
      onResolved: (_, put) => void finishEntry(session, put?.snoozedUntil),
      onSelectedItem: item => { follow(session, item); readAhead(session); },
    };
    session.opening = openEntry(session, hooks);
    try {
      const handle = session.handle = await session.opening;
      if (!handle) return revert(session, previous);
      handle.onDispose?.(hooks.onClose);
      if (fromList && handle.addHeaderAction) addBack(handle, fromList, host);
    } catch (e) { revert(session, previous); openFailed(host)(e); }
  }

  // Kinds come from operation metadata, never from the editable title.
  const messageOperations=new Set(['telegram_send', 'telegram_send_file', 'agents_message_send']);
  // the last two are older preference proposals still found on past Signoffs
  const preferenceOperations = new Set(['preference_set', 'skill_rule_set', 'experience_rule_check']);
  const sessionOperations = new Set(['sessions_start', 'schedules_session_set', 'sessions_type_save']);
  const signoffPaths = {
    message: 'M21 11.5a8.5 8.5 0 0 1-8.5 8.5 9 9 0 0 1-4-.9L3 21l1.9-5.5a9 9 0 0 1-.9-4A8.5 8.5 0 0 1 12.5 3H13a8.5 8.5 0 0 1 8 8v.5Z',
    email: 'M3 5h18v14H3zM3 5l9 7 9-7',
    approval: 'M9 5H5v16h14V5h-4M9 3h6v4H9zM8 14l3 3 5-6',
    read: 'M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12ZM12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6Z',
    request:'M12 20a8 8 0 1 0 0-16 8 8 0 0 0 0 16Z',
    learning: 'M2 9l10-5 10 5-10 5L2 9ZM6 11v5c0 1.5 3 3 6 3s6-1.5 6-3v-5M22 9v6',
    preference: 'M12 5a3 3 0 1 0-5.997.125 4 4 0 0 0-2.526 5.77 4 4 0 0 0 .556 6.588A4 4 0 1 0 12 18ZM12 5a3 3 0 1 1 5.997.125 4 4 0 0 1 2.526 5.77 4 4 0 0 1-.556 6.588A4 4 0 1 1 12 18ZM15 13a4.5 4.5 0 0 1-3-4 4.5 4.5 0 0 1-3 4M17.6 6.5a3 3 0 0 0 .4-1.375M6.003 5.125A3 3 0 0 0 6.401 6.5M3.477 10.896a4 4 0 0 1 .585-.396M19.938 10.5a4 4 0 0 1 .585.396M6 18a4 4 0 0 1-1.967-.516M19.967 17.484A4 4 0 0 1 18 18',
    // the same drawing as the Calendar launcher (T_VIEW_ICON.calendar)
    calendar: 'M5 5h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2ZM16 3v4M8 3v4M3 11h18M8 15h2M14 15h2',
    session: 'M4 14a1 1 0 0 1-.78-1.63l9.9-10.2a.5.5 0 0 1 .86.46l-1.92 6.02A1 1 0 0 0 13 10h7a1 1 0 0 1 .78 1.63l-9.9 10.2a.5.5 0 0 1-.86-.46l1.92-6.02A1 1 0 0 0 11 14z',
  };
  const isDeltaProposal = s => typeof s?.request_key === 'string' && s.request_key.startsWith('agentic-delta-proposal:');
  const toRead = s => !!s.to_read || s.input?.kind === 'acknowledge';
  // `asks` on a queue row names the kind (true from an older server means a question); a listed Signoff shows it by its form.
  const askKinds = ['question', 'request', 'browser_action'];
  const askKind=s=>s.asks===true ? 'question' : [s.asks, s.input?.kind].find(kind => askKinds.includes(kind)) || null;
  const asks=s=>!!askKind(s);
  const sized = svg => (svg || '').replace('<svg ', '<svg width="15" height="15" ');
  const timelineIcon = () => typeof T_VIEW_ICON === 'object' ? sized(T_VIEW_ICON.timeline) : '';
  const browserIcon = () => typeof CHAT_VIEW_ICONS === 'object' ? sized(CHAT_VIEW_ICONS.browser) : '';
  const restKind = s => {
    const renderer = () => window.signoffMessageRenderer?.(s.operation_name), operation = s.operation_name || '';
    return toRead(s) ? 'read' : isDeltaProposal(s) ? 'learning' : asks(s) ? askKind(s)
      : preferenceOperations.has(operation) ? 'preference'
      : operation.startsWith('calendar_event_') ? 'calendar'
      : renderer()?.email || /^(account_email_|email_)(send|reply|forward)$/.test(operation) || ['email.send', 'email.batch'].includes(s.platform?.submission?.tool) ? 'email'
      : messageOperations.has(operation) || renderer()?.message ? 'message'
      : sessionOperations.has(operation) ? 'session' : 'approval';
  };
  const signoffKind = s => {
    if (s.operation_name === 'timeline_file') return 'filing';
    return !toRead(s) && askKind(s) === 'browser_action' ? 'browser' : restKind(s);
  };
  const glyph = (kind, svg) => `<span class="attention-signoff" data-signoff-kind="${kind}" aria-hidden="true">${svg}</span>`;
  const drawn = (kind, mark) => glyph(kind, `<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round">${mark}</svg>`);
  const signoffIcon = s => {
    if(s.operation_name==='timeline_file' && timelineIcon())return glyph('filing', timelineIcon());
    const browser = !toRead(s) && askKind(s) === 'browser_action' && browserIcon();
    if (browser) return glyph('browser', browser);
    if (s.operation_name === 'expert_message_send') return drawn('expert', `<path d="${signoffPaths.session}"/>`);
    const kind = restKind(s);
    return drawn(kind, kind==='question' ? '<text x="12" y="20" text-anchor="middle" font-family="Inter, system-ui, sans-serif" font-size="22" font-weight="600" fill="currentColor" stroke="none">?</text>' : `<path d="${signoffPaths[kind]}"/>`);
  };
  const icon = item => item.kind === 'signoff' ? signoffIcon(item)
    : typeof identityAvatar === 'function' ? identityAvatar('agent', item.agent_name,
      {agent_id: item.agent_id, ...(typeof globalAgentProfile === 'function' ? globalAgentProfile(item.agent_id) : null), ...item.presentation})
    : '<span aria-hidden="true">✉</span>';
  const askWord = (s, read, browser) => toRead(s) ? read : {question: 'Question', request: 'Request', browser_action: browser}[askKind(s)] || 'Review';
  const label = item => item.kind === 'signoff' ? `${askWord(item, 'Attention', 'Browser')} · ${item.title}` : `${item.agent_name} · ${item.text}`;
  const reminderIcon = typeof SG_BELL === 'string' ? SG_BELL : '';
  const viewedIds = item => item.viewed_ids?.length ? item.viewed_ids : [item.id];
  function destination({kind, agent_id, thread_id, source, project, id}) {
    if (kind === 'global' && agent_id) return JSON.stringify(['global', agent_id]);
    if (kind === 'thread' && thread_id) return JSON.stringify(['thread', thread_id]);
    if (kind === 'thread' && source?.id) return JSON.stringify(['thread', agent_id, source.type, source.project_id || project || null, source.id]);
    return id;
  }
  // One chip per conversation: the newest row (the API orders newest first) carries every id, so one dismissal clears the group.
  function distinctDestinations(rows){
    const groups = new Map();
    for (const row of rows) {
      if (row.kind === 'signoff' || row.kind === 'reminder' || row.signoff_id || row.source?.type === 'signoff') continue;
      const key = destination(row), kept = groups.get(key), ids = viewedIds(row);
      if (!kept) { groups.set(key, {...row, viewed_ids: [...ids]}); continue; }
      kept.viewed_ids = [...new Set([...kept.viewed_ids, ...ids])];
      // legacy delivery and native chat share one DM: keep the newest preview but open the live conversation
      if (row.kind === 'global' && row.chat) kept.chat = true;
    }
    return [...groups.values()];
  }
  const button = item => {
    const signoff = item.kind === 'signoff', name = esc(label(item));
    return `<button type="button" class="attention-chip" data-attention-key="${esc(item.id)}" title="${name}\nRight-click to dismiss" aria-label="${name}">${icon(item)}<span class="attention-label">${esc(signoff ? item.title : item.text)}</span></button>`;
  };
  function paint(host){
    if (!host.isConnected) { mounts.delete(host); return; }
    const rows = items.filter(unseen), more = rows.length - 6;
    const empty = queueError ? 'Attention unavailable' : loading ? 'Loading attention…' : 'Nothing new';
    host.innerHTML = `<div class="attention-stack">${rows.slice(0, 6).map(button).join('')}${flag(more > 0, `<button type="button" class="attention-more" data-attention-more aria-label="Show all ${rows.length} attention items">+${more}</button>`)}${flag(!rows.length, `<span class="attention-empty">${empty}</span>`)}</div>${flag(queueError, '<button type="button" class="quiet attention-retry" data-attention-retry>Retry</button>')}`;
  }
  function paintAll() {
    mounts.forEach(paint);
    const rows = items.filter(unseen);
    for (const host of lists)
      if (host.isConnected) host.innerHTML = rows.map(button).join('') || '<p class="muted">Nothing new</p>';
      else lists.delete(host);
    paintSignoffs();
  }

  const unseen = item => !viewedIds(item).every(id => acknowledged.has(id));
  const signoffRows = id => queueRows.filter(row => row.signoff_id === id || row.source?.type === 'signoff' && row.source.id === id);
  const signoffUnread = id => pendingUnread.has(id) || signoffRows(id).some(unseen);
  const reminderUnread = r => queueRows.some(row => row.id === reminderKey(r) && unseen(row));
  function acceptQueue(data) {
    queueRows = data.items || [];
    items = distinctDestinations(queueRows);
    discardedKeys = new Set(data.discarded || []);
    queueError = '';
    queueOkAt = Date.now();
  }

  // Yellow dot while a timed (not all-day) event starts within 30 minutes, discarded or not. The launcher repaints its own
  // label and title, so the text goes in aria-description and data attributes.
  function paintCalendarDot(host) {
    const launcher = host.closest?.('.agfocus-surfaces')?.querySelector?.('[data-focus-surface="calendar"]');
    if (!launcher) return;
    const now = Date.now(), starts = row => Date.parse(row.event.start);
    const soon = calendarRows.filter(r => typeof r.event?.start === 'string' && r.event.start.length !== 10 && starts(r) > now && starts(r) - 1800000 <= now)
      .sort((a, b) => starts(a) - starts(b))[0];
    if (!soon) {
      for (const name of ['data-calendar-soon', 'data-calendar-soon-label', 'aria-description']) if (launcher.hasAttribute(name)) launcher.removeAttribute(name);
      return;
    }
    const start = new Date(soon.event.start);
    const time = typeof calendarTime === 'function' ? calendarTime(start) : start.toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
    const text = `Event soon: ${soon.event.title || 'Untitled event'} at ${time}`;
    launcher.setAttribute('data-calendar-soon', 'true');
    for (const name of ['data-calendar-soon-label', 'aria-description']) launcher.setAttribute(name, text);
  }
  // Each event pops up once per page session; events already over at the first pass stay quiet.
  function notifyCalendar() {
    try {
      if (typeof notify !== 'function' || typeof calendarToastLine !== 'function' || typeof embeddedAgentPane !== 'undefined' && embeddedAgentPane) return;
      if (!calendarLoaded || !queueOkAt) return;
      const now = Date.now(), first = !calendarNotifyStarted;
      calendarNotifyStarted = true;
      for (const {key, event, appear, retire} of calendarRows) {
        if (!(appear <= now) || retire <= now || discardedKeys.has(key) || pendingDiscards.has(key) || calendarNotified.has(key)) continue;
        calendarNotified.add(key);
        if (first && calendarEventSpan(event).end <= now) continue;
        const done = () => discardCalendar(key);
        const open = () => Promise.resolve(calendarOpen(event, calendarCalendars, () => {}, event, document.activeElement, {card: true, onDone: done}));
        notify({text: event.title || 'Event', sub: calendarToastLine(event, now), icon: typeof T_VIEW_ICON === 'object' ? T_VIEW_ICON.calendar : undefined,
          onClick: open, actions: [{label: 'Open', run: open}, {label: 'Got it', run: done}]});
      }
    } catch (e) { console.error(e); }
  }
  // repaints on each minute while a strip is mounted, so the Calendar dot and snoozed chips change on time
  function armMinute() {
    clearTimeout(minuteTimer);
    minuteTimer = setTimeout(() => { if (signoffMounts.size) { paintSignoffs(); armMinute(); } }, 60050 - Date.now() % 60000);
  }

  const unconfirmed = () => flag(signoffsRemembered, ' disabled data-unconfirmed="true"');
  const chip = (css, data, unread, attrs, name, title, body) => `<button type="button" class="focus-signoff-chip${css}" ${data} data-unread="${unread}"${attrs} aria-label="${name}" title="${title}">${body}</button>`;
  const hint = (name, blocking, unsaved, unread) => `${name}${flag(blocking, ' (blocking)')}${flag(unsaved, ' (not saved)')}\nRight-click to mark ${unread ? 'read' : 'unread'}`;
  function groupChip(kind, list) {
    const unread = !signoffsRemembered && list.some(s => signoffUnread(s.id)), blocking = list.some(isBlocking), unsaved = list.some(s => notSaved.has(s.id));
    const [name] = KINDS[kind];
    // plain approvals always wear the clipboard
    return chip(' focus-group-chip', `data-signoff-group="${kind}"`, unread, unconfirmed() + stateAttrs(blocking, unsaved),
      `${name} · ${list.length}${stateWords(' · ', blocking, unread, unsaved)}`, hint(`${name} (${list.length})`, blocking, unsaved, unread),
      `${signoffIcon(kind === 'approval' ? {} : list[0])}<span class="focus-group-count">${list.length}</span>`);
  }
  function remindersChip() {
    const unread = dueReminders.some(reminderUnread), count = dueReminders.length;
    return chip(' focus-group-chip', 'data-reminder-group="reminders"', unread, '', `Reminders · ${count}${flag(unread, ' · Unread')}`, `Reminders (${count})`,
      `${reminderIcon}<span class="focus-group-count">${count}</span>`);
  }
  const filingsChip = list => chip(' focus-filings-chip', 'data-filings-group', !signoffsRemembered && list.some(s => signoffUnread(s.id)), unconfirmed(),
    `Filings to review · ${list.length}`, `Filings to review (${list.length})`,
    `${signoffIcon(list[0])}<span class="focus-filings-count">${list.length}</span>`);
  function filingChip(s, naming) {
    const title = esc(naming?.(s.id) || s.title), unread = !signoffsRemembered && signoffUnread(s.id), unsaved = notSaved.has(s.id), blocking = isBlocking(s);
    return chip('', `data-signoff-key="${esc(s.id)}"`, unread, unconfirmed() + stateAttrs(blocking, unsaved),
      `${askWord(s, 'Read', 'Browser action')} ${title}${stateWords(' · ', blocking, unread, unsaved)}`, hint(title, blocking, unsaved, unread),
      signoffIcon(s));
  }

  const CHIP_KEYS=['data-reminder-group', 'data-signoff-key', 'data-signoff-group'];
  // Chips are updated in place, so a repaint between press and release cannot turn a click into a miss.
  function patchChips(host, html) {
    // hosts without real elements
    if (typeof document.createElement !== 'function' || !host.children) { host.innerHTML = html; return; }
    const identity = el => {
      const name = CHIP_KEYS.find(key => el.hasAttribute(key));
      return name ? `${name}=${el.getAttribute(name)}`
        : [el.tagName, el.className, ...[...el.attributes].map(a => a.name).filter(n => n.startsWith('data-')).sort()].join('|');
    };
    const template = document.createElement('template'), old = new Map();
    template.innerHTML = html;
    for (const el of [...host.children]) {
      const id = identity(el);
      if (old.has(id)) el.remove();
      else old.set(id, el);
    }
    const wanted = [...template.content.children].map(fresh => {
      const id = identity(fresh), el = old.get(id);
      if (!el) return fresh;
      old.delete(id);
      for (const {name} of [...el.attributes]) if (!fresh.hasAttribute(name)) el.removeAttribute(name);
      for (const {name, value} of [...fresh.attributes]) if (el.getAttribute(name) !== value) el.setAttribute(name, value);
      if (el.innerHTML !== fresh.innerHTML) el.innerHTML = fresh.innerHTML;
      return el;
    });
    for (const el of old.values()) el.remove();
    wanted.forEach((el, i) => { if (host.children[i] !== el) host.insertBefore(el, host.children[i] || null); });
    for (const node of [...host.childNodes]) if (node.nodeType !== 1) node.remove();
  }
  function paintSignoffs(){
    for (const [host, {filter, name}] of signoffMounts) {
      if (!host.isConnected) { signoffMounts.delete(host); continue; }
      paintCalendarDot(host);
      let html = '';
      if (!filter) {
        if (dueReminders.length) html += remindersChip();
        if (recoveryCount) html += '<button type="button" class="btn-line btn-sm" data-reminder-recovery>Unconfirmed reminder changes</button>';
      }
      // two or more filings share one chip; every other kind has a queue chip
      const filings = shownSignoffs(host).filter(isFiling);
      if (filings.length) html += filings.length > 1 ? filingsChip(filings) : filingChip(filings[0], name);
      for (const kind of groupKinds) {
        const list = groupList(kind, host);
        if (list.length) html += groupChip(kind, list);
      }
      if (host._signoffHTML !== html) {
        const focused = document.activeElement, key = host.contains?.(focused) && focused?.matches?.(CHIP_SELECTOR) ? chipKey(focused) : null;
        patchChips(host, html);
        host._signoffHTML = html;
        host.hidden = !html;
        if (key) [...host.querySelectorAll(CHIP_SELECTOR)].find(other => chipKey(other) === key)?.focus({preventScroll: true});
      }
      host.hidden = !html;
    }
    notifyCalendar();
    paintSelection();
    if (selected?.kind === 'list') paintList(selected);
    // onboarding decides whether its pointer to the first Signoff is due
    if(!signoffsRemembered){if(signoffs.length && typeof onboarding!=='undefined')onboarding.signoffHint();}
  }

  async function loadSignoffs(){
    try {
      const rows = [], seen = new Set();
      let cursor = null;
      do {
        const query = new URLSearchParams({states: 'pending', limit: '50'});
        if (cursor) query.set('cursor', cursor);
        const data = coreData(await api('/root/signoffs?' + query));
        if (!Array.isArray(data.items)) throw new Error('Invalid signoff list');
        rows.push(...data.items);
        cursor = data.next_cursor;
        if (cursor && seen.has(cursor)) throw new Error('Repeated signoff page');
        seen.add(cursor);
      } while (cursor);
      const pending = rows.filter(s => s.state === 'pending');
      signoffs = [...new Map(pending.filter(s => unresolved(listEntry('signoff', s))).map(s => [s.id, s])).values()];
      succeeded(sources.signoffs);
      signoffsRemembered = false;
      remember();
      if (typeof sgPruneDetails === 'function') sgPruneDetails(pending.map(s => s.id));
      for (const id of notSaved) if (!signoffs.some(s => s.id === id)) notSaved.delete(id);
    } catch (e) {
      sources.signoffs.error = e.message;
      if (accessLost(e)) { signoffs = []; signoffsRemembered = false; sources.signoffs.okAt = 0; }
    } finally { paintSignoffs(); }
  }
  // A failed read keeps the last result; lost access drops it and counts as no error.
  function failed(source, e, fallback, drop) {
    if (!accessLost(e)) { source.error = e.message || fallback; return; }
    drop();
    source.error = '';
  }
  function succeeded(source, partial = '') {
    source.error = partial;
    source.okAt = Date.now();
  }
  async function loadReminders() {
    try {
      dueReminders = (await remindersOwnerDue()).filter(r => unresolved(listEntry('reminders', r)));
      succeeded(sources.reminders);
    } catch (e) { failed(sources.reminders, e, 'Reminders unavailable', () => { dueReminders = []; }); }
  }
  // the browser reads the owner's calendars itself
  async function loadCalendar() {
    if (typeof calendarQueueLoad !== 'function') return;
    try {
      const data = await calendarQueueLoad();
      calendarRows = data.items;
      calendarCalendars = data.calendars;
      calendarLoaded = true;
      succeeded(sources.calendar, data.errors.join(' · '));
    } catch (e) { failed(sources.calendar, e, 'Calendar unavailable', () => { calendarRows = []; calendarCalendars = []; }); }
  }

  const sources = {
    signoffs: {load: loadSignoffs},
    reminders: {load: () => typeof remindersOwnerDue === 'function' ? loadReminders() : null},
    calendar: {load: loadCalendar},
  };
  function armSource(source, ms = 60000) {
    clearTimeout(source.timer);
    source.timer = setTimeout(() => void (source.promise || readSource(source)), ms);
  }
  // Per source: one read in flight plus one trailing, each painting on its own, and a 60 s timer. `ordinary` (a mount)
  // reuses a read in flight or a success under 60 s old. A hidden tab reads nothing.
  function readSource(source, ordinary) {
    if (document.hidden) return Promise.resolve();
    if (!ordinary) source.okAt = 0;
    if (!signoffMounts.size) return Promise.resolve();
    if (source.promise) {
      if (!ordinary) source.again = true;
      return source.promise;
    }
    const age = Date.now() - source.okAt;
    if (ordinary && !source.error && age < 60000) { armSource(source, 60000 - age); return Promise.resolve(); }
    return source.promise = (async () => {
      try {
        do { source.again = false; await source.load(); paintSignoffs(); } while (source.again && signoffMounts.size);
      } finally {
        source.promise = null;
        clearTimeout(source.timer);
        if (signoffMounts.size) armSource(source);
      }
    })();
  }
  function refreshSignoffs(ordinary = false, names = Object.keys(sources)) {
    return Promise.all(names.map(name => readSource(sources[name], ordinary))).then(() => {});
  }

  // Any unread one marks all read, otherwise all unread; neither decides a Signoff.
  function toggleRead(list) {
    if (list.some(s => signoffUnread(s.id))) {
      if (list.filter(s => pendingUnread.delete(s.id)).length) paintSignoffs();
      void acknowledge(list.flatMap(s => [signoffKey(s), ...signoffRows(s.id).flatMap(viewedIds)]), true);
      return;
    }
    const keys = list.map(signoffKey);
    for (const key of keys) acknowledged.delete(key);
    for (const s of list) pendingUnread.add(s.id);
    paintSignoffs();
    void persist({unviewed: keys}, () => list.forEach(s => pendingUnread.delete(s.id)), 'Not marked as unread.', true);
  }
  function signoffMenu(event) {
    const host = event.currentTarget, target = event.target.closest('[data-signoff-key],[data-signoff-group]');
    if (!target || !host.contains(target) || target.dataset.unconfirmed) return;
    const {signoffGroup, signoffKey: id} = target.dataset;
    const list = signoffGroup ? groupList(signoffGroup, host) : signoffs.filter(s => s.id === id);
    if (!list.length) return;
    event.preventDefault();
    toggleRead(list);
  }
  function signoffClick(event) {
    const host = event.currentTarget, hit = selector => event.target.closest(selector);
    if (hit('[data-reminder-recovery]')) { void remindersOpenUnconfirmed(); return; }
    if (hit('[data-unconfirmed]')?.dataset?.unconfirmed) return;
    if (hit('[data-filings-group]')) { void openFilings(host).catch(openFailed(host)); return; }
    const queue = hit('[data-signoff-group],[data-reminder-group]');
    if (queue) {
      const group = queue.dataset.reminderGroup ? 'reminders' : queue.dataset.signoffGroup;
      // the list has no Close button, so its chip toggles it; a queue of one opens its item at once
      if (listShowing(group, host)) { void selected.handle.close(); return; }
      const only = listItems(group, host);
      if (only.length === 1) void selectEntry(listEntry(group, only[0]), host);
      else void openList(group, host);
      return;
    }
    const target = hit('[data-signoff-key]');
    const entry = target && entries(host).find(e => entryKey(e) === chipKey(target));
    if (entry) void selectEntry(entry, host);
  }
  // Approve all runs the ordinary approve route one filing at a time; failures are reported on their own cards.
  function openFilings(queueHost) {
    return window.focusExpansion.open({title: 'Filings to review', mount(host) {
      const box = document.createElement('div');
      box.className = 'filings-review';
      host.append(box);
      const cards = new Map(), renderer = window.signoffMessageRenderer?.('timeline_file');
      let busy = false, alive = true, summary = '', loadError = '';
      const preview = card => renderer?.preview(card.s.preview);
      const approvable = card => !!card.s && card.s.state === 'pending' && !card.done && preview(card)?.ok === true;
      const reason = e => e?.message || 'the request failed';
      const actions = card => {
        const off = flag(busy, ' disabled');
        return `<div class="filing-actions"><input type="text" class="filing-note" data-filing-note maxlength="2000" placeholder="${card.s.rejection_requires_message ? 'Reason (required to reject)' : 'Note to the coordinator (optional)'}" aria-label="Note to the coordinator" value="${esc(card.note || '')}"${off}><button type="button" class="btn-line sg-reject" data-filing-decide="reject"${off}>Reject</button><button type="button" class="btn-main sg-approve" data-filing-decide="approve"${off}>Approve</button></div>`;
      };
      const repaint = () => {
        if (!alive) return;
        const list = [...cards.values()], ready = list.filter(approvable).length;
        box.innerHTML = `<div class="filings-bar"><button type="button" class="btn-main sg-approve" data-filings-approve-all${flag(busy || !ready, ' disabled')}>${busy ? 'Working…' : `Approve all (${ready})`}</button></div>`
          + flag(loadError, `<p class="sg-notice" role="alert">${esc(loadError)}</p>`) + flag(summary, `<p class="sg-notice" role="status">${esc(summary)}</p>`)
          + list.map(card => `<section class="filing-card" data-filing="${esc(card.id)}"><h3>${esc(card.s?.title || 'Filing')}</h3>${card.s ? preview(card)?.html || '' : ''}${approvable(card) ? actions(card) : ''}${card.status ? `<p class="filing-status" role="status">${esc(card.status)}</p>` : ''}</section>`).join('');
      };
      // true once the server confirmed it; either way the card's status says the outcome
      const send = async (card, action, feedback) => {
        const {proposal_revision, payload_hash, status_revision} = card.s, reject = action === 'reject';
        try {
          const decided = coreData(await post(`/root/signoffs/${encodeURIComponent(card.id)}/${action}`,
            {proposal_revision, payload_hash, expected_status_revision: status_revision, idempotency_key: newRequestId(), feedback}))?.signoff;
          if (!decided || decided.id !== card.id || decided.state === 'pending') throw new Error('the decision could not be verified');
          card.done = true;
          card.status = reject ? 'Rejected' : 'Approved';
        } catch (e) { card.status = `Not ${reject ? 'rejected' : 'approved'}: ${reason(e)}`; }
        return !!card.done;
      };
      const finish = () => { busy = false; repaint(); void refreshSignoffs(false, ['signoffs']); };
      const approveAll = async () => {
        if (busy) return;
        busy = true; summary = ''; repaint();
        let approved = 0, refused = 0;
        for (const card of cards.values()) {
          if (!alive) break;
          if (!approvable(card)) continue;
          if (await send(card, 'approve', null)) approved++;
          else refused++;
          repaint();
        }
        summary = `${approved} approved${flag(refused, `, ${refused} not approved`)}.`;
        finish();
      };
      const decide = async (card, action) => {
        if (busy || !approvable(card)) return;
        const note = (card.note || '').trim() || null, reject = action === 'reject';
        if (reject && card.s.rejection_requires_message && !note) { card.status = 'Add a reason to reject.'; repaint(); return; }
        busy = true; summary = ''; card.status = reject ? 'Rejecting…' : 'Approving…'; repaint();
        await send(card, action, note);
        finish();
      };
      const cardOf = element => element && cards.get(element.closest('[data-filing]')?.dataset?.filing);
      const click = event => {
        if (event.target.closest('[data-filings-approve-all]')) { void approveAll(); return; }
        const pressed = event.target.closest('[data-filing-decide]'), card = cardOf(pressed);
        if (card) void decide(card, pressed.dataset.filingDecide === 'reject' ? 'reject' : 'approve');
      };
      // the note lives on its card, so a repaint keeps what was typed
      const input = event => {
        const field = event.target.closest?.('[data-filing-note]'), card = cardOf(field);
        if (card) card.note = field.value;
      };
      box.addEventListener('click', click);
      box.addEventListener('input', input);
      const load = async () => {
        const ids = shownSignoffs(queueHost).filter(isFiling).map(s => s.id);
        for (const id of ids) cards.set(id, {id, s: null, status: 'Loading…'});
        repaint();
        await Promise.all(ids.map(async id => {
          const card = cards.get(id);
          try { card.s = coreData(await api(`/root/signoffs/${encodeURIComponent(id)}`)).signoff; card.status = ''; }
          catch (e) { card.status = `Could not load this filing: ${reason(e)}`; }
        }));
        if (!ids.length) loadError = 'No filings are waiting.';
        repaint();
      };
      void load();
      return () => { alive = false; box.removeEventListener('click', click); box.removeEventListener('input', input); };
    }});
  }

  async function loadQueue() {
    const request = ++generation;
    loading = true;
    try {
      const data = coreData(await api('/root/attention-queue'));
      if (request === generation) acceptQueue(data);
    } catch (e) {
      if (request !== generation) return;
      if (accessLost(e)) { acceptQueue({}); queueOkAt = 0; }
      queueError = e.message;
    } finally { loading = false; paintAll(); }
  }
  function armQueue(ms) {
    clearTimeout(timer);
    timer = setTimeout(() => void (loadPromise || refresh()), ms);
  }
  // One read at a time plus one trailing for explicit triggers; `ordinary` (a mount) reuses a read in flight or under 10 s old.
  // During saves it returns the write chain, and the read starts after them without being awaited.
  function refresh(ordinary = false) {
    if (saving) { refreshAfterSave = true; return writes; }
    if (ordinary) {
      if (loadPromise) return loadPromise;
      const age = Date.now() - queueOkAt;
      if (!queueError && age < 10000) { armQueue(10000 - age); return Promise.resolve(); }
    }
    if (document.hidden) return Promise.resolve();
    if (loadPromise) { loadAgain = true; return loadPromise; }
    return loadPromise = (async () => {
      try {
        do { loadAgain = false; await loadQueue(); } while (loadAgain && !saving && watched());
        if (loadAgain && saving) refreshAfterSave = true;
      } finally {
        loadPromise = null;
        clearTimeout(timer);
        if (watched()) armQueue(10000);
      }
    })();
  }
  // Writes are serialized, and `generation` stops an older read from restoring what one removed. A refused write runs
  // `undo` and says `failure`, if given; `settles` runs `undo` after success too.
  function persist(change, undo, failure, settles) {
    saving++; generation++;
    const saved = writes.then(async () => {
      const abort = new AbortController(), limit = setTimeout(() => abort.abort(), 15000);
      try {
        acceptQueue(coreData(await post('/root/attention-queue', change, {signal: abort.signal})));
        if (settles) undo();
        paintAll();
      } catch (e) {
        undo(); paintAll();
        if (failure) say(`${failure} ${e.name === 'AbortError' ? 'Qorqbot took too long to answer. Try again.' : e.message}`,
          {at: [...signoffMounts.keys(), ...mounts].find(host => host.isConnected) || null, error: true});
      } finally {
        clearTimeout(limit);
        if (!--saving && refreshAfterSave) { refreshAfterSave = false; void refresh(); }
      }
    });
    writes = saved.catch(() => {});
    return saved;
  }
  // `own`: the owner's click, so a refusal is said
  function acknowledge(ids, own) {
    const keys = [...new Set(ids || [])].filter(id => !acknowledged.has(id));
    if (!keys.length) return Promise.resolve();
    for (const key of keys) acknowledged.add(key);
    paintAll();
    return persist({viewed: keys}, () => keys.forEach(key => acknowledged.delete(key)), own && 'Not marked as read.');
  }
  // never touches the provider event
  function discardCalendar(key) {
    if (!key || pendingDiscards.has(key) || discardedKeys.has(key)) return Promise.resolve();
    pendingDiscards.add(key);
    paintAll();
    return persist({discarded: [key]}, () => pendingDiscards.delete(key), 'The event was not taken off the list.', true);
  }
  // A decision leaves the strip at once; if refused, the chip returns where it was, marked "Not saved".
  function signoffNotSaved(id) {
    const kept = left.get(id);
    if (!kept) return false;
    for (const key of resolved) if (key.startsWith(`signoff:${id}:`)) resolved.delete(key);
    if (!signoffs.some(s => s.id === id)) signoffs.splice(kept.index, 0, kept.item);
    notSaved.add(id);
    paintSignoffs();
    return true;
  }
  function signoffDecided(id) {
    left.delete(id);
    if (notSaved.delete(id)) paintSignoffs();
  }
  function openSignoff(id) {
    const host = [...signoffMounts.keys()].find(node => node.isConnected);
    const entry = host && entries(host).find(e => e.kind === 'signoff' && e.id === id);
    if (entry) void selectEntry(entry, host);
    return !!entry;
  }
  const onScreen = element => element.getClientRects().length > 0 && !element.closest('[hidden],[inert],[aria-hidden="true"]')
    && getComputedStyle(element).visibility !== 'hidden';
  function signoffViewed(s, element) {
    if (!document.hidden && (!element || element.isConnected && onScreen(element))) void acknowledge([signoffKey(s)]);
  }
  function reminderViewed(r) {
    if (!document.hidden && r.state === 'due' && r.occurrence_id) void acknowledge([reminderKey(r)]);
  }

  // A conversation's read cursor clears its row once it loads; legacy entries have none, so their text shows before clearing.
  async function openItem(item) {
    if (item.kind === 'global' && !item.chat) {
      await window.focusExpansion.open({title: item.agent_name, agentId: item.agent_id, mount(host) {
        const message = document.createElement('p'), go = document.createElement('button');
        message.className = 'attention-message';
        message.textContent = item.body || item.text || '';
        go.type = 'button';
        go.className = 'btn-main';
        go.textContent = 'Open chat';
        go.onclick = () => void replyNotifications.open(item);
        host.append(message, go);
        void acknowledge(item.viewed_ids);
        return () => { go.onclick = null; };
      }});
      return;
    }
    const chat = item.chat && document.querySelector(`[data-global-chat="${CSS.escape(item.agent_id)}"]`);
    if (chat && onScreen(chat)) {
      chat.querySelector('.gchat-jump')?.click();
      chat.querySelector('.gchat-composer textarea')?.focus({preventScroll: true});
    } else await replyNotifications.open(item);
  }
  function dismiss(event) {
    const target = event.target.closest('[data-attention-key]');
    const item = target && items.find(row => row.id === target.dataset.attentionKey);
    if (!item) return;
    event.preventDefault();
    event.stopPropagation();
    void acknowledge(viewedIds(item), true);
  }
  // returns the detach
  function listen(host, click, menu) {
    host.addEventListener('click', click);
    host.addEventListener('contextmenu', menu);
    return () => { host.removeEventListener('click', click); host.removeEventListener('contextmenu', menu); };
  }
  function clicks(event) {
    const target = event.target.closest('button');
    if (!target) return;
    if (target.hasAttribute('data-attention-retry')) { void refresh(); return; }
    if (target.hasAttribute('data-attention-more')) {
      void window.focusExpansion.open({title: 'New attention', mount(host) {
        host.classList.add('attention-all');
        host.innerHTML = items.filter(unseen).map(button).join('');
        lists.add(host);
        const detach = listen(host, clicks, dismiss);
        return () => { lists.delete(host); detach(); };
      }});
      return;
    }
    const item = items.find(row => row.id === target.dataset.attentionKey);
    if (item) void openItem(item).catch(openFailed(target));
  }

  // `name(id)` renames a Signoff, `opener(item, hooks)` opens one in place of sgFocusOpen, `filter(s)` limits which show.
  function mountSignoffs(host, name, opener, filter) {
    const calendarListener = () => void refreshSignoffs(false, ['calendar']);
    if (typeof calendarChanges !== 'undefined') calendarChanges.add(calendarListener);
    signoffMounts.set(host, {name, opener, filter: typeof filter === 'function' ? filter : null});
    const detach = listen(host, signoffClick, signoffMenu);
    armMinute();
    paintSignoffs();
    void refreshSignoffs(true);
    void refresh(true);
    void refreshReminderRecovery();
    if (!filter && typeof uiSpeed !== 'undefined') void readSource(sources.signoffs, true).then(() => {
      if (sources.signoffs.okAt && signoffMounts.has(host)) uiSpeed.ready('focus');
    });
    return () => {
      if (typeof calendarChanges !== 'undefined') calendarChanges.delete(calendarListener);
      if (selected?.host === host) select(null);
      signoffMounts.delete(host);
      detach();
      delete host._signoffHTML;
      if (signoffMounts.size) return;
      clearTimeout(minuteTimer);
      for (const source of Object.values(sources)) clearTimeout(source.timer);
      if (!mounts.size) clearTimeout(timer);
    };
  }
  function mount(host) {
    mounts.add(host);
    const detach = listen(host, clicks, dismiss);
    paint(host);
    void refresh(true);
    return () => {
      mounts.delete(host);
      detach();
      if (!watched()) clearTimeout(timer);
    };
  }

  const refreshWatched = () => { if (watched()) void refresh(); };
  // What the change stream feeds (live-views.js) is read when it brought something new, not after every change.
  const fed = name => typeof liveViews !== 'undefined' && liveViews.fed(name);
  const queueChanged = () => { if (!fed('attention-queue')) refreshWatched(); };
  if (typeof liveViews !== 'undefined') {
    liveViews.on('attention-queue', refreshWatched);
    liveViews.on('signoffs', () => void refreshSignoffs(false, ['signoffs']));
    liveViews.on('reminders-due', () => void refreshSignoffs(false, ['reminders']));
  }
  const recoverMounted = () => { if (signoffMounts.size) void refreshReminderRecovery(); };
  document.addEventListener('reminder-attempts-changed', recoverMounted);
  document.addEventListener('reply-notifications-changed', () => { if (signoffMounts.size) paintSignoffs(); queueChanged(); });
  if (typeof onTabBack === 'function') onTabBack(() => { refreshWatched(); void refreshSignoffs(); recoverMounted(); });
  if (typeof onChange === 'function') {
    onChange(['signoffs'], null, () => { if (!fed('signoffs')) void refreshSignoffs(false, ['signoffs']); queueChanged(); });
    // replies and other rows have their own change kind, which leaves the chip sources alone
    onChange(['attention'], null, queueChanged);
  }
  return {discardCalendar, signoffViewed, signoffNotSaved, signoffDecided, openSignoff, forgetSignoffs, signoffIcon,
    reminderViewed, refresh, refreshSignoffs, paintSignoffs, mountSignoffs, mount};
})();
