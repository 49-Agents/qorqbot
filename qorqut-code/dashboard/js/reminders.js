// A reminder is a message schedule; the owner's only writes are snooze and dismiss. Views use the flat shape of remFromSchedule.
const REM_STATES = {scheduled: 'Scheduled', due: 'Due', paused: 'Paused', ended: 'Ended', dismissed: 'Dismissed', cancelled: 'Cancelled'};
const REM_WEEKDAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];

const remId = reminder => reminder?.reminder_id ?? reminder?.id ?? null;
const remNormalize = reminder => reminder ? {...reminder, reminder_id: remId(reminder)} : reminder;
function remFromSchedule(schedule) {
  const r = schedule?.reminder;
  if (!r) return null;
  const when = schedule.when || {}, ended = schedule.status === 'ended';
  return {reminder_id: r.reminder_id, id: r.reminder_id, revision: schedule.revision,
    state: r.state || (ended ? 'ended' : r.due ? 'due' : schedule.status === 'paused' ? 'paused' : 'scheduled'),
    text: r.text, time_critical: r.time_critical === true, linked_item: r.linked_item || null, link_available: r.link_available !== false,
    recipient_id: r.recipient_id, creator_id: r.creator_id, project_id: r.project_id ?? null, occurrence_id: r.occurrence_id || null,
    due_at: r.due_at || null, next_at: schedule.next_at || null,
    at: when.kind === 'once' ? when.at : (r.due ? r.due_at : schedule.next_at) || null,
    recurrence: when.kind === 'cron' ? {schedule: when.cron, timezone: when.timezone} : null,
    notification_delivery: r.notification_delivery || null};
}
// A result names a schedule or an already flat reminder.
const remFromResult = data => data?.schedule ? remFromSchedule(data.schedule) : data?.reminder ? remNormalize(data.reminder) : null;
const remMutable = reminder => !!remId(reminder) && reminder.revision != null && ['scheduled', 'due'].includes(reminder.state);
const remSelf = () => state.session?.principal_id || null;
function remPath(reminder, op, project = null) {
  const id = reminder?.project_id;
  const slug = project || (id != null ? (state.projects || []).find(b => b.id === id || b.project_id === id)?.slug : null);
  return slug ? `/project/${encodeURIComponent(slug)}/operations/${op}` : `/root/operations/${op}`;
}

const remPad = n => String(n).padStart(2, '0');
// datetime-local text is wall time in the app zone; null when invalid or skipped by a DST gap.
function remInstant(local) {
  const [, day, hour, minute] = /^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})/.exec(String(local || '')) || [];
  const at = day ? sjInstant(day, Number(hour), Number(minute)) : null;
  return Number.isFinite(at?.getTime()) ? at : null;
}
// ISO 8601 with the app zone's offset at that wall time.
function remOffsetISO(local) {
  const at = remInstant(local);
  if (!at) return null;
  const {date, hour, time} = sjParts(at);
  const wall = Date.UTC(+date.slice(0, 4), date.slice(5, 7) - 1, +date.slice(8, 10), hour, +time.slice(3));
  const offset = Math.round((wall - at.getTime()) / 60000), size = Math.abs(offset);
  return `${date}T${time}:00${offset < 0 ? '-' : '+'}${remPad(Math.floor(size / 60))}:${remPad(size % 60)}`;
}
function remLocalInput(value) {
  const date = new Date(value);
  return value && Number.isFinite(date.getTime()) ? `${sjDate(date)}T${sjTime(date)}` : '';
}
function remFormatTime(value) { return relativeDueTime(value); }
// Only daily and weekly five-field crons; `weekday` 0 is Sunday, null is every day.
function remCronParts(schedule) {
  const [, minute, hour, day] = /^(\d{1,2}) (\d{1,2}) \* \* (\*|[0-6])$/.exec(String(schedule || '').trim()) || [];
  if (!day || +minute > 59 || +hour > 23) return null;
  return {time: `${remPad(+hour)}:${remPad(+minute)}`, weekday: day === '*' ? null : +day};
}
function remRecurrenceText(recurrence) {
  if (!recurrence) return 'One time';
  const {schedule, timezone} = recurrence, zone = timezone ? ` (${timezone})` : '', parts = remCronParts(schedule);
  if (!parts) return `Repeats · ${schedule}${zone}`;
  return `${parts.weekday == null ? 'Daily' : 'Every ' + REM_WEEKDAYS[parts.weekday]} at ${parts.time}${zone}`;
}
const REM_CHECK = '<svg width="12" height="12" viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 7.5l3 3 6-7"/></svg>';
// lower-cased to follow the word "repeats"
const remRepeatNotice = recurrence => remRecurrenceText(recurrence).replace(/^Repeats · /, '').replace(/^[A-Z]/, c => c.toLowerCase());
const remSameTime = (a, b) => !!a && !!b && Number.isFinite(Date.parse(a)) && Date.parse(a) === Date.parse(b);
const remLinkText = link => link ? `${({task: 'Work', email: 'Email', project: 'Project', table: 'Table', signoff: 'Signoff', action: 'Action'}[link.type] || link.type)} ${link.id}` : '';
const remWho = reminder => reminder.recipient_name || reminder.recipient_display_name || (reminder.recipient_id && reminder.recipient_id === remSelf() ? 'You' : reminder.recipient_id) || '—';
const remFail = error => /conflict|stale|revision|precondition|state_changed|occurrence|invalid_transition/i.test(String(error?.code || ''));

// Unconfirmed writes live only in memory and are shown only after a fresh owner-session read.
const remAttempts = new Map();
const remAttemptChanged = () => document.dispatchEvent(new Event('reminder-attempts-changed'));
async function remVerifiedOwner() {
  const session = await loadSession(true);
  if (!session || session.principal_kind !== 'human' || session.is_owner !== true || !session.principal_id)
    throw new Error('Could not verify the owner session. Retry.');
  return session.principal_id;
}
const remAttemptGroup = (owner, reminder, project, kind) => JSON.stringify([owner, remPath(reminder, 'schedules_get', project), kind, remId(reminder), reminder?.occurrence_id ?? null]);
async function remAttempt(reminder, project, kind, op, args) {
  const owner = await remVerifiedOwner(), group = remAttemptGroup(owner, reminder, project, kind);
  const identity = newRequestId();
  return {identity, group, owner, occurrence: reminder?.occurrence_id ?? null, path: remPath(reminder, op, project), op,
    label: reminder?.text || args.text || 'Reminder',
    scheduled: args.at || reminder?.due_at || reminder?.at || reminder?.recurrence?.schedule || '',
    args: {...args, idempotency_key: identity}};
}
// An attempt is kept for retry only when the server may have applied it.
const remUncertain = error => !error.code || ['invalid_response', 'request_timeout'].includes(error.code) || [408, 429].includes(error.httpStatus) || error.httpStatus >= 500;
async function remSubmitAttempt(attempt) {
  if (await remVerifiedOwner() !== attempt.owner) throw new Error('The reminder belongs to a different owner session.');
  let uncertain = false;
  try {
    const raw = coreData(await post(attempt.path, attempt.args)), reminder = remFromSchedule(raw?.schedule);
    if (attempt.op === 'schedules_message_dismiss' && (!reminder || remId(reminder) !== attempt.args.reminder_id || reminder.revision == null
      || !['scheduled', 'due', 'paused', 'dismissed', 'cancelled', 'ended'].includes(reminder.state)
      || reminder.state === 'due' && reminder.occurrence_id === attempt.occurrence))
      throw Object.assign(new Error('The reminder dismissal could not be confirmed.'), {code: 'invalid_response'});
    return {...raw, reminder};
  } catch (error) {
    uncertain = remUncertain(error);
    throw error;
  } finally {
    if (uncertain) remAttempts.set(attempt.identity, attempt); else remAttempts.delete(attempt.identity);
    remAttemptChanged();
    if (typeof uiReads !== 'undefined') uiReads.invalidate('reminders-due');   // whatever reads next sees this write
  }
}
const remPending = (owner, reminder, project, kind) => [...remAttempts.values()].filter(a => a.group === remAttemptGroup(owner, reminder, project, kind));
const remMatching = (owner, reminder, project, kind, op, args) => remPending(owner, reminder, project, kind).find(({op: sent, args: {idempotency_key, ...rest}}) => sent === op && JSON.stringify(rest) === JSON.stringify(args));
const remAttemptLabel = a => [a.label, a.scheduled, a.op.replace('schedules_message_', ''), a.occurrence ? 'occurrence ' + a.occurrence : ''].filter(Boolean).join(' · ');

// In-flight actions from notifications and chips: repeated calls share one write.
const remDismissals = new Map();
remDismissals.run = (flights, key, reminder, op, args, check) => {
  if (flights.has(key)) return flights.get(key);
  const work = (async () => {
    check();
    const scope = reminder.project_id;
    if (scope != null && !(state.projects || []).some(p => (p.id === scope || p.project_id === scope) && p.slug))
      throw new Error('The reminder project is no longer accessible.');
    const owner = await remVerifiedOwner();
    if (remSelf() !== owner || reminder.recipient_id !== owner) throw new Error('Could not verify the reminder owner.');
    if (remPending(owner, reminder, null, 'detail').length)
      throw new Error('This reminder has an unconfirmed change. Use Unconfirmed reminder changes to retry.');
    const attempt = await remAttempt(reminder, null, 'detail', op, args);
    if (attempt.owner !== owner || remSelf() !== owner) throw new Error('The owner session changed. Retry.');
    const result = await remSubmitAttempt(attempt);
    if (typeof attentionQueue !== 'undefined') void attentionQueue.refreshSignoffs();
    return result;
  })();
  flights.set(key, work);
  work.finally(() => flights.delete(key)).catch(() => {});
  return work;
};
function remindersDismissDue(reminder) {
  const id = remId(reminder), occurrence = reminder?.occurrence_id;
  return remDismissals.run(remDismissals, JSON.stringify([id, occurrence]), reminder, 'schedules_message_dismiss',
    {reminder_id: id, occurrence_id: occurrence}, () => {
      if (!id || reminder.revision == null || reminder.state !== 'due' || !occurrence)
        throw new Error('This reminder occurrence is no longer available.');
    });
}
const remSnoozes = new Map();
function remindersSnoozeDue(reminder, date) {
  const id = remId(reminder), occurrence = reminder?.occurrence_id, until = remOffsetISO(remLocalInput(date));
  return remDismissals.run(remSnoozes, JSON.stringify([id, occurrence, until]), reminder, 'schedules_message_snooze',
    {reminder_id: id, until, ...(occurrence ? {occurrence_id: occurrence} : {})}, () => {
      if (!id || reminder.revision == null || !remMutable(reminder)) throw new Error('This reminder is no longer available.');
      if (!(date.getTime() > Date.now())) throw new Error('Choose a future date and time.');
    });
}

// `opts.onChange(reminder|null, op)` follows every applied or refreshed result.
function remindersDetailMount(host, initial, opts = {}) {
  let current = remNormalize(initial), busy = false, owner = null, duplicate = null, error = '', gone = false, disposed = false, loaded = false;
  const box = document.createElement('div');
  box.className = 'rem-detail';
  host.append(box);
  const alive = () => !disposed && box.isConnected;
  const acknowledge = () => {
    if (loaded && !gone && alive() && !document.hidden && box.getClientRects().length
      && !box.closest('[hidden],[inert],[aria-hidden="true"]') && typeof attentionQueue !== 'undefined')
      attentionQueue.reminderViewed(current);
  };
  window.addEventListener('focus', acknowledge);
  document.addEventListener('visibilitychange', acknowledge);

  const button = (label, className, onclick, disabled = busy) => {
    const node = elt('button', className, label);
    node.type = 'button';
    node.disabled = disabled;
    node.onclick = onclick;
    return node;
  };
  const wrap = (tag, className, ...children) => {
    const node = elt(tag, className);
    node.append(...children);
    return node;
  };
  // the focus key restores focus after a repaint
  const action = (label, key, className, onclick) => {
    const node = button(label, className, onclick);
    node.dataset.remFocus = key;
    return node;
  };
  const later = event => laterMenu(event.currentTarget, choose, {note: current.recurrence ? 'Skips repeats until then.' : ''});
  const done = occurrence_id => () => run('schedules_message_dismiss', {occurrence_id});
  function linked(item) {
    if (typeof agentOpenRecordReference !== 'function') return remLinkText(item);
    const node = button(remLinkText(item), 'rem-link-open', () => void Promise.resolve(agentOpenRecordReference(item))
      .catch(() => say('The linked item could not be opened.', {at: node, error: true})), false);
    node.setAttribute('aria-label', 'Open linked ' + remLinkText(item));
    return node;
  }
  // the failure line, unconfirmed and duplicate requests, and the gone notice
  function statusNodes() {
    const message = elt('p', 'ferr rem-error', error);
    message.setAttribute('role', 'alert');
    message.hidden = !error;
    const out = [message], mine = owner && remSelf() === owner;
    const offer = (text, ...buttons) => wrap('div', 'rem-pending', elt('p', 'rem-note', text), ...buttons);
    const retry = attempt => void run(attempt.op, {}, attempt);
    for (const attempt of mine ? remPending(owner, initial, opts.project, 'detail') : [])
      out.push(offer(`Unconfirmed: ${remAttemptLabel(attempt)}`, button('Retry the same request', 'btn-line btn-sm', () => retry(attempt))));
    if (mine && duplicate?.owner === owner) out.push(offer('This request is unconfirmed. Retry the same request or cancel.',
      button('Retry same request', 'btn-line btn-sm', () => { const attempt = duplicate; duplicate = null; retry(attempt); }),
      button('Cancel', 'btn-sm', () => { duplicate = null; paint(); })));
    if (gone) out.push(elt('p', 'muted', 'This reminder is no longer available.'));
    return out;
  }
  // the Focus review shows a reminder as a Signoff card
  function paintCard(r, mutable) {
    const when = r.state === 'due' ? 'due ' + remFormatTime(r.due_at || r.at)
      : r.state === 'scheduled' ? 'scheduled · ' + remFormatTime(r.next_at || r.at)
      : String(REM_STATES[r.state] || r.state || '').toLowerCase();
    const repeats = r.recurrence ? 'repeats ' + remRepeatNotice(r.recurrence) : '';
    const body = wrap('div', 'sg-detail-body', wrap('div', 'sg-attention-meta',
      elt('p', 'sg-notice', ['Reminder', when, repeats].filter(Boolean).join(' · '))));
    let link = null;
    if (r.linked_item && r.link_available !== false) {
      link = elt('p', '', 'Linked: ');
      link.append(linked(r.linked_item));
    } else if (r.link_available === false) link = elt('p', 'muted', 'Linked item not available to you.');
    if (link) body.append(wrap('div', 'sg-preview', wrap('div', 'sg-report', link)));
    body.append(...statusNodes());
    if (mutable) {
      const actions = wrap('div', 'sg-actions', action('Later', 'later', 'sg-later', later));
      if (r.state === 'due' && r.occurrence_id) {
        const finish = action('Done', 'done', 'sg-approve sg-primary-action', done(r.occurrence_id));
        finish.insertAdjacentHTML?.('afterbegin', REM_CHECK);
        actions.append(finish);
      }
      body.append(actions);
    }
    const row = wrap('article', 'sg-row sg-open', wrap('div', 'sg-detail', body));
    Object.assign(row.dataset, {state: 'pending', input: '1', kind: 'acknowledge'});
    box.append(wrap('div', 'sg-focus sg-body sg-single', wrap('div', 'sg', wrap('section', 'sg-toread', wrap('div', 'sg-rows', row)))));
  }
  function paintPlain(r, mutable) {
    box.append(elt('h2', 'rw-reminder-text rem-text', r.text || 'Reminder'));
    const zone = r.recurrence?.timezone, next = r.next_at || r.at;
    const fields = [['State', REM_STATES[r.state] || r.state || '—']];
    if (r.state === 'due' && r.due_at) fields.push(['Due', remFormatTime(r.due_at, zone)]);
    if (next && !(r.state === 'due' && remSameTime(next, r.due_at)) && (r.state !== 'dismissed' && r.state !== 'cancelled' || !r.next_at))
      fields.push([r.state === 'due' && r.recurrence && r.next_at ? 'Next' : 'Scheduled for', remFormatTime(next, zone)]);
    fields.push(['Repeat', remRecurrenceText(r.recurrence)], ['For', remWho(r)]);
    if (r.time_critical) fields.push(['Priority', 'Time-critical']);
    const list = elt('dl', 'rem-fields');
    for (const [label, value] of fields) list.append(elt('dt', '', label), elt('dd', '', value));
    if (r.linked_item && r.link_available !== false) {
      const cell = elt('dd', ''), link = linked(r.linked_item);
      if (typeof link === 'string') cell.textContent = link;
      else cell.append(link);
      list.append(elt('dt', '', 'Linked'), cell);
    }
    else if (r.link_available === false) list.append(elt('dt', '', 'Linked'), elt('dd', 'muted', 'Not available to you'));
    box.append(list, ...statusNodes());
    if (!mutable) return;
    const actions = elt('div', 'rem-actions');
    if (r.state === 'due' && r.occurrence_id) actions.append(action('Done', 'done', 'btn-main', done(r.occurrence_id)));
    actions.append(action('Later', 'later', 'btn-line', later));
    box.append(actions);
  }
  function paint() {
    const focusKey = box.contains(document.activeElement) ? document.activeElement.dataset.remFocus : null;
    box.replaceChildren();
    if (focusKey) queueMicrotask(() => {
      if (alive() && document.activeElement === document.body) box.querySelector(`[data-rem-focus="${focusKey}"]`)?.focus({preventScroll: true});
    });
    (opts.reviewLayout ? paintCard : paintPlain)(current, !gone && remMutable(current));
  }
  function choose(date) {
    if (!(date.getTime() > Date.now())) { error = 'Choose a future date and time.'; paint(); return; }
    const occurrence = current.occurrence_id;
    void run('schedules_message_snooze', {until: remOffsetISO(remLocalInput(date)), ...(occurrence ? {occurrence_id: occurrence} : {})});
  }
  // Lost access or a removed source drops the actions; any other failure keeps the last content. True when refreshed.
  async function reload() {
    let data;
    try {
      data = coreData(await post(remPath(current, 'schedules_get', opts.project), {schedule_id: remId(current)}));
    } catch (failure) {
      if (!alive()) return false;
      if (accessLost(failure) || sourceGone(failure)) { gone = true; paint(); opts.onChange?.(null, 'schedules_get'); }
      else { error = uiFailure(failure, {load: true}); paint(); }
      return false;
    }
    if (!alive()) return false;
    const fresh = remFromResult(data);
    if (fresh) { current = fresh; gone = false; error = ''; loaded = true; }
    paint();
    if (fresh) acknowledge();
    opts.onChange?.(current, 'schedules_get');
    return !!fresh;
  }
  // `saved` retries the identical request under its old key.
  async function run(op, extra, saved = null) {
    if (busy || !saved && !remMutable(current)) return;
    const args = {reminder_id: remId(current), ...extra};
    busy = true;
    error = '';
    paint();
    try {
      let attempt = saved;
      if (!attempt) {
        const verified = await remVerifiedOwner();
        duplicate = remMatching(verified, current, opts.project, 'detail', op, args) || null;
        if (duplicate) return;
        attempt = await remAttempt(current, opts.project, 'detail', op, args);
        if (attempt.owner !== verified) throw new Error('The owner session changed. Retry.');
      }
      const data = await remSubmitAttempt(attempt);
      if (saved || !data.reminder) await reload(); else current = remNormalize(data.reminder);
      opts.onChange?.(current, op);
    } catch (failure) {
      if (!alive()) return;
      if (accessLost(failure) || sourceGone(failure)) { gone = true; opts.onChange?.(null, op); }
      else if (remFail(failure)) {
        if (await reload()) error = 'This reminder changed since you opened it. It was refreshed; check and try again.';
      } else error = failure.message || uiFailure(failure);
    } finally {
      busy = false;
      await refreshPending();
      if (alive()) { paint(); acknowledge(); }
    }
  }
  async function refreshPending() {
    owner = null;
    if (alive()) paint();
    try { owner = await remVerifiedOwner(); }
    catch (failure) { error = failure.message; }
    if (alive()) paint();
  }
  const onFocus = () => { owner = null; if (alive()) paint(); void refreshPending(); };
  window.addEventListener('focus', onFocus);
  paint();
  void refreshPending();
  // a legacy result lacks occurrence and recurrence
  if (remId(current)) void reload();
  return {
    reminder: () => current,
    isBusy: () => busy,
    refresh: reload,
    dispose() {
      disposed = true;
      window.removeEventListener('focus', onFocus);
      window.removeEventListener('focus', acknowledge);
      document.removeEventListener('visibilitychange', acknowledge);
      box.remove();
    },
  };
}

function remindersOpenDetail(reminder, opts = {}) {
  return window.focusExpansion.open({title: reminder.text || 'Reminder', mount(host, session) {
    const surface = host.closest('.agfocus-surface');
    surface?.classList.add('agfocus-review-open', 'agfocus-reminder-open');
    session.setTitle(reminder.text || 'Reminder');
    host.replaceChildren();
    const view = remindersDetailMount(host, reminder, {...opts, reviewLayout: true, onChange: (next, op) => {
      if (next?.text) session.setTitle(next.text);
      opts.onChange?.(next, op);
    }});
    session.setBeforeLeave(async () => !view.isBusy());
    return () => {
      view.dispose();
      surface?.classList.remove('agfocus-review-open', 'agfocus-reminder-open');
      opts.onClose?.();
    };
  }});
}

// Stays reachable even when an applied dismissal already removed the due chip.
function remindersOpenUnconfirmed() {
  return window.focusExpansion.open({title: 'Unconfirmed reminder changes', mount(host, session) {
    let disposed = false, busy = false, owner = null, error = '', confirming = null;
    const button = (label, className, onclick, disabled = busy) => {
      const node = elt('button', className, label);
      node.type = 'button';
      node.disabled = disabled;
      node.onclick = onclick;
      return node;
    };
    async function refresh(keepError = false) {
      owner = null;
      paint();
      try {
        owner = await remVerifiedOwner();
        if (!keepError) error = '';
      } catch (failure) { error = failure.message; }
      if (!disposed && session.isCurrent()) paint();
    }
    async function retry(attempt) {
      if (busy) return;
      busy = true;
      error = '';
      paint();
      try {
        await remSubmitAttempt(attempt);
        if (typeof attentionQueue !== 'undefined') void attentionQueue.refreshSignoffs();
      } catch (failure) { error = failure.message || 'Could not confirm the reminder change. Retry.'; }
      finally { busy = false; await refresh(true); }
    }
    async function forget(attempt) {
      if (confirming !== attempt.identity) { confirming = attempt.identity; paint(); return; }
      busy = true;
      paint();
      try {
        if (await remVerifiedOwner() !== attempt.owner) throw new Error('The owner session changed. Retry.');
        remAttempts.delete(attempt.identity);
        confirming = null;
        remAttemptChanged();
      } catch (failure) { error = failure.message; }
      finally { busy = false; await refresh(true); }
    }
    function paint() {
      if (disposed) return;
      host.replaceChildren();
      const line = text => host.append(elt('p', '', text));
      if (error) {
        const message = elt('p', '', error);
        message.setAttribute('role', 'alert');
        host.append(message, button('Retry session check', 'btn-line btn-sm', () => void refresh(), false));
      }
      if (!owner) { line('Checking the owner session…'); return; }
      const attempts = [...remAttempts.values()].filter(a => a.owner === owner);
      if (!attempts.length) line('No unconfirmed reminder changes.');
      for (const attempt of attempts) {
        const asked = confirming === attempt.identity, row = elt('div', 'rem-pending');
        row.append(elt('p', '', remAttemptLabel(attempt)),
          button('Retry same request', 'btn-line btn-sm', () => retry(attempt)),
          button(asked ? 'Confirm forget' : 'Forget', 'btn-sm', () => forget(attempt)));
        if (asked) row.append(elt('p', '', 'Forget removes only this local reminder of the request; it does not undo any remote change.'));
        host.append(row);
      }
    }
    const onFocus = () => { owner = null; paint(); void refresh(); };
    window.addEventListener('focus', onFocus);
    session.setBeforeLeave(async () => !busy);
    void refresh();
    return () => { disposed = true; window.removeEventListener('focus', onFocus); };
  }});
}

// The owner's own open occurrences in every readable scope, never those of a selected agent.
async function remindersOwnerList(cursor) {
  await loadSession();
  const recipient = remSelf();
  const data = coreData(await post('/root/operations/schedules_list',
    {shape: 'reminder', due: true, limit: 100, ...(recipient ? {recipient_id: recipient} : {}), ...(cursor ? {cursor} : {})}, {}, cursor ? null : 'reminders-due'));
  if (!Array.isArray(data?.schedules)) return data;
  return {reminders: data.schedules.map(remFromSchedule).filter(Boolean), next_cursor: data.next_cursor || null};
}
// The Focus strip, its count and the reminder cards share one read. `force` never takes an earlier answer, only a read still
// running. A read that a change overtook is made once more.
async function remindersOwnerDue({force = false} = {}) {
  const read = () => uiReads.read('reminders-due', remindersReadDue, {maxAge: 5000, force});
  try { return await read(); }
  catch (error) {
    if (error?.name !== 'AbortError') throw error;
    return read();
  }
}
async function remindersReadDue() {
  const rows = [], seen = new Set();
  let cursor = null;
  do {
    const data = await remindersOwnerList(cursor);
    if (!Array.isArray(data.reminders)) throw new Error('Invalid reminder list');
    rows.push(...data.reminders.map(remNormalize).filter(r => r.state === 'due'));
    cursor = data.next_cursor || null;
    if (cursor && seen.has(cursor)) throw new Error('Repeated reminder page');
    seen.add(cursor);
  } while (cursor);
  return [...new Map(rows.map(r => [r.reminder_id, r])).values()]
    .sort((a, b) => String(a.due_at || a.at).localeCompare(String(b.due_at || b.at)));
}

// Each due occurrence is shown once per page session; a time-critical one also rings, even in a hidden tab.
const reminderNotifications = (() => {
  const seen = new Set();
  let inflight = null, timer;
  function show(reminder, key, critical) {
    const text = reminder.text || 'Reminder due', tag = 'reminder:' + key;
    const openDue = () => remindersOpenDetail(reminder, {onChange: () => {
      if (typeof attentionQueue !== 'undefined') void attentionQueue.refreshSignoffs();
    }});
    const dismiss = () => remindersDismissDue(reminder);
    const snooze = choice => () => remindersSnoozeDue(reminder, laterTime(choice));
    notify({text, sub: (critical ? 'Time-critical' : 'Reminder') + ' · due ' + remFormatTime(reminder.due_at || reminder.at),
      reminder: true, urgent: critical, onDismiss: dismiss, onClick: openDue,
      actions: [{label: 'In 1 hour', run: snooze('1h')}, {label: 'Tomorrow', run: snooze('tomorrow')}, {label: 'Done', run: dismiss}]});
    if (critical && typeof urgentAlert !== 'undefined')
      urgentAlert.ring({key: tag, title: 'Time-critical', body: text, tag, onClick: openDue});
    else if (typeof desktopNotify !== 'undefined')
      desktopNotify.send({kind: 'reminders', title: 'Reminder', body: text, tag, onClick: openDue});
  }
  async function run() {
    // quiet: hidden and reminder notifications off, so only time-critical ones are shown
    const quiet = tabHiddenFor('reminders');
    try {
      // Forced, so a reminder that became due a moment ago never waits for the next poll.
      for (const reminder of await remindersOwnerDue({force: true})) {
        const key = `${remId(reminder)}:${reminder.occurrence_id || reminder.due_at || reminder.at || ''}`;
        const critical = reminder.time_critical === true;
        if (seen.has(key) || quiet && !critical) continue;
        seen.add(key);
        show(reminder, key, critical);
      }
    } catch (_) { /* the next poll retries; shown occurrences stay recorded */ }
    finally { inflight = null; clearTimeout(timer); timer = setTimeout(poll, 30000); }
  }
  async function poll() { return inflight ||= run(); }
  return {start: poll};
})();
if (typeof embeddedAgentPane === 'undefined' || !embeddedAgentPane) {
  reminderNotifications.start();
  onTabBack(() => void reminderNotifications.start(), {focus: false});
}
