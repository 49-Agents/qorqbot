// Shared reminders: one API wrapper and one detail view for the owner strip (Focus and Attention) and the record reader.
// A reminder is a message schedule: it is read through schedules_list / schedules_get and the owner's only writes are
// schedules_message_snooze and schedules_message_dismiss (a dismissal names the occurrence it saw). The owner creates, edits
// and cancels reminders by asking Ordubashy; there is no editor here. The views below keep one flat reminder shape, built by
// remFromSchedule from the schedule and its `reminder` block.
const REM_STATES = {scheduled: 'Scheduled', due: 'Due', paused: 'Paused', ended: 'Ended', dismissed: 'Dismissed', cancelled: 'Cancelled'};
const REM_WEEKDAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];

const remId = reminder => reminder?.reminder_id ?? reminder?.id ?? null;
// Legacy plain results carry `id`; keep one shape for the views below.
const remNormalize = reminder => reminder ? {...reminder, reminder_id: remId(reminder)} : reminder;
// One schedule detail (schedules_get / schedules_list item, or a snooze/dismiss result) -> the flat reminder the views use.
// `state` is the reminder service's own (scheduled, due, paused, dismissed, cancelled); a block without it falls back to the schedule's
// status. A linked item the viewer cannot read arrives as null with link_available false.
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
// The reminder named by a result: a schedule (the new tools) or an already-flat reminder (a record lookup).
const remFromResult = data => data?.schedule ? remFromSchedule(data.schedule) : data?.reminder ? remNormalize(data.reminder) : null;
const remMutable = reminder => !!remId(reminder) && reminder.revision != null && ['scheduled', 'due'].includes(reminder.state);
// The installation's one clock (Settings > Timezone), never the browser's own zone.
const remZone = () => SJ_ZONE;
const remSelf = () => state.session?.principal_id || null;

// A reminder in a project scope is read and written through that project's route; Global uses the root route.
function remPath(reminder, op, project = null) {
  const slug = project || (reminder?.project_id != null
    ? (state.projects || []).find(b => b.id === reminder.project_id || b.project_id === reminder.project_id)?.slug : null);
  return slug ? `/project/${encodeURIComponent(slug)}/operations/${op}` : `/root/operations/${op}`;
}
async function remCall(reminder, op, args = {}, project = null) {
  return coreData(await post(remPath(reminder, op, project), args));
}

const remPad = n => String(n).padStart(2, '0');
// datetime-local text is a wall time in the app zone -> the instant it names, or null (invalid, or skipped by a DST gap).
function remInstant(local) {
  const match = /^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})/.exec(String(local || ''));
  const at = match ? sjInstant(match[1], Number(match[2]), Number(match[3])) : new Date(NaN);
  return Number.isFinite(at.getTime()) ? at : null;
}
// datetime-local text -> ISO 8601 with the app zone's explicit offset for that wall time.
function remOffsetISO(local) {
  const at = remInstant(local);
  if (!at) return null;
  const shown = sjParts(at), wall = Date.UTC(+shown.date.slice(0, 4), +shown.date.slice(5, 7) - 1, +shown.date.slice(8, 10), shown.hour, +shown.time.slice(3));
  const offset = Math.round((wall - at.getTime()) / 60000), sign = offset < 0 ? '-' : '+', abs = Math.abs(offset);
  return `${shown.date}T${shown.time}:00${sign}${remPad(Math.floor(abs / 60))}:${remPad(abs % 60)}`;
}
// An instant -> datetime-local text in the app zone.
function remLocalInput(value) {
  const date = new Date(value);
  if (!value || !Number.isFinite(date.getTime())) return '';
  return `${sjDate(date)}T${sjTime(date)}`;
}
function remFormatTime(value) { return relativeDueTime(value); }
// Simple daily/weekly schedules map onto the existing five-field cron; anything else is edited as custom cron.
function remCronParts(schedule) {
  const match = /^(\d{1,2}) (\d{1,2}) \* \* (\*|[0-6])$/.exec(String(schedule || '').trim());
  if (!match || +match[1] > 59 || +match[2] > 23) return null;
  return {time: `${remPad(+match[2])}:${remPad(+match[1])}`, weekday: match[3] === '*' ? null : Number(match[3])};
}
function remRecurrenceText(recurrence) {
  if (!recurrence) return 'One time';
  const parts = remCronParts(recurrence.schedule), zone = recurrence.timezone ? ` (${recurrence.timezone})` : '';
  if (!parts) return `Repeats · ${recurrence.schedule}${zone}`;
  return parts.weekday == null ? `Daily at ${parts.time}${zone}` : `Every ${REM_WEEKDAYS[parts.weekday]} at ${parts.time}${zone}`;
}
const REM_CHECK = '<svg width="12" height="12" viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 7.5l3 3 6-7"/></svg>';
// "repeats every Monday at 09:00 (UTC)": the recurrence text without its leading capital.
const remRepeatNotice = recurrence => remRecurrenceText(recurrence).replace(/^Repeats · /, '').replace(/^[A-Z]/, c => c.toLowerCase());
const remSameTime = (a, b) => !!a && !!b && Number.isFinite(Date.parse(a)) && Date.parse(a) === Date.parse(b);
const remLinkText = link => link ? `${({task: 'Work', email: 'Email', project: 'Project', table: 'Table', signoff: 'Signoff', action: 'Action'}[link.type] || link.type)} ${link.id}` : '';
const remWho = reminder => reminder.recipient_name || reminder.recipient_display_name || (reminder.recipient_id && reminder.recipient_id === remSelf() ? 'You' : reminder.recipient_id) || '—';
const remFail = error => /conflict|stale|revision|precondition|state_changed|occurrence|invalid_transition/i.test(String(error?.code || ''));
// Uncertain writes remain in memory and are exposed only after a fresh owner-session read.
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
  const key = newRequestId();
  return {identity:key, group, owner, occurrence:reminder?.occurrence_id ?? null, path:remPath(reminder, op, project), op,
    label:reminder?.text || args.text || 'Reminder', scheduled:args.at || reminder?.due_at || reminder?.at || reminder?.recurrence?.schedule || '',
    args:{...args, idempotency_key:key}};
}
const remUncertain = error => !error.code || ['invalid_response','request_timeout'].includes(error.code) || [408,429].includes(error.httpStatus) || error.httpStatus >= 500;
async function remSubmitAttempt(attempt) {
  const owner = await remVerifiedOwner();
  if (owner !== attempt.owner) throw new Error('The reminder belongs to a different owner session.');
  try {
    const raw = coreData(await post(attempt.path, attempt.args)), reminder = remFromSchedule(raw?.schedule);
    if (attempt.op === 'schedules_message_dismiss' && (!reminder || remId(reminder) !== attempt.args.reminder_id || reminder.revision == null ||
        !['scheduled','due','paused','dismissed','cancelled','ended'].includes(reminder.state) ||
        (reminder.state === 'due' && reminder.occurrence_id === attempt.occurrence)))
      throw Object.assign(new Error('The reminder dismissal could not be confirmed.'), {code:'invalid_response'});
    remAttempts.delete(attempt.identity); remAttemptChanged();
    return {...raw, reminder};
  } catch (error) {
    if (remUncertain(error)) remAttempts.set(attempt.identity, attempt);
    else remAttempts.delete(attempt.identity);
    remAttemptChanged();
    throw error;
  }
}
const remPending = (owner, reminder, project, kind) => [...remAttempts.values()].filter(a => a.group === remAttemptGroup(owner, reminder, project, kind));
const remMatching = (owner, reminder, project, kind, op, args) => remPending(owner, reminder, project, kind).find(a => a.op === op && JSON.stringify(Object.fromEntries(Object.entries(a.args).filter(([key]) => key !== 'idempotency_key'))) === JSON.stringify(args));
const remAttemptLabel = a => [a.label, a.scheduled, a.op.replace('schedules_message_', ''), a.occurrence ? 'occurrence ' + a.occurrence : ''].filter(Boolean).join(' · ');
const remDismissals = new Map();
function remindersDismissDue(reminder) {
  const key=JSON.stringify([remId(reminder),reminder?.occurrence_id]);
  if (remDismissals.has(key)) return remDismissals.get(key);
  const work=(async()=>{
    if (!remId(reminder) || reminder.revision == null || reminder.state !== 'due' || !reminder.occurrence_id)
      throw new Error('This reminder occurrence is no longer available.');
    if (reminder.project_id != null && !(state.projects || []).some(b=>(b.id===reminder.project_id || b.project_id===reminder.project_id) && b.slug))
      throw new Error('The reminder project is no longer accessible.');
    const owner=await remVerifiedOwner();
    if (remSelf() !== owner || reminder.recipient_id !== owner) throw new Error('Could not verify the reminder owner.');
    const args={reminder_id:remId(reminder),occurrence_id:reminder.occurrence_id};
    if (remMatching(owner,reminder,null,'detail','schedules_message_dismiss',args) || remPending(owner,reminder,null,'detail').length || remPending(owner,reminder,null,'editor').length)
      throw new Error('This reminder has an unconfirmed change. Use Unconfirmed reminder changes to retry.');
    const attempt=await remAttempt(reminder,null,'detail','schedules_message_dismiss',args);
    if (attempt.owner !== owner || remSelf() !== owner) throw new Error('The owner session changed. Retry.');
    const result=await remSubmitAttempt(attempt);
    if (typeof attentionQueue !== 'undefined') void attentionQueue.refreshSignoffs();
    return result;
  })();
  remDismissals.set(key,work);
  work.finally(()=>remDismissals.delete(key)).catch(()=>{});
  return work;
}

// Snooze one due occurrence from a notification: the same checks, request identity and unconfirmed-retry handling as a dismissal.
const remSnoozes = new Map();
function remindersSnoozeDue(reminder, date) {
  const at = remOffsetISO(remInputOf(date)), key = JSON.stringify([remId(reminder), reminder?.occurrence_id, at]);
  if (remSnoozes.has(key)) return remSnoozes.get(key);
  const work = (async () => {
    if (!remId(reminder) || reminder.revision == null || !remMutable(reminder))
      throw new Error('This reminder is no longer available.');
    if (!Number.isFinite(date.getTime()) || date.getTime() <= Date.now()) throw new Error('Choose a future date and time.');
    if (reminder.project_id != null && !(state.projects || []).some(b => (b.id === reminder.project_id || b.project_id === reminder.project_id) && b.slug))
      throw new Error('The reminder project is no longer accessible.');
    const owner = await remVerifiedOwner();
    if (remSelf() !== owner || reminder.recipient_id !== owner) throw new Error('Could not verify the reminder owner.');
    const args = {reminder_id: remId(reminder), until: at, ...(reminder.occurrence_id ? {occurrence_id: reminder.occurrence_id} : {})};
    if (remMatching(owner, reminder, null, 'detail', 'schedules_message_snooze', args) || remPending(owner, reminder, null, 'detail').length || remPending(owner, reminder, null, 'editor').length)
      throw new Error('This reminder has an unconfirmed change. Use Unconfirmed reminder changes to retry.');
    const attempt = await remAttempt(reminder, null, 'detail', 'schedules_message_snooze', args);
    if (attempt.owner !== owner || remSelf() !== owner) throw new Error('The owner session changed. Retry.');
    const result = await remSubmitAttempt(attempt);
    if (typeof attentionQueue !== 'undefined') void attentionQueue.refreshSignoffs();
    return result;
  })();
  remSnoozes.set(key, work);
  work.finally(() => remSnoozes.delete(key)).catch(() => {});
  return work;
}

// Snooze presets use the viewer's own clock and write an explicit offset.
const REM_SNOOZES = [['1h', '1 hour'], ['3h', '3 hours'], ['tomorrow', 'Tomorrow 9:00'], ['week', 'Next week']];
function remSnoozeTime(option, now = new Date()) {
  if (option === '1h' || option === '3h') return new Date(now.getTime() + (option === '1h' ? 1 : 3) * 3600000);
  const next = new Date(now); next.setHours(9, 0, 0, 0); next.setDate(next.getDate() + (option === 'week' ? 7 : 1));
  return next;
}
const remInputOf = date => remLocalInput(date);

// ---------------------------------------------------------------- detail (shared by modal and record reader)
// Controller for one reminder. `opts.onChange(reminder|null, op)` runs after an applied or refreshed result.
function remindersDetailMount(host, initial, opts = {}) {
  let current = remNormalize(initial), busy = false, verifiedOwner = null, duplicate = null, error = '', gone = false, snoozeOpen = false, disposed = false, loaded = false;
  const box = document.createElement('div');
  box.className = 'rem-detail';
  host.append(box);
  const alive = () => !disposed && box.isConnected;
  const acknowledge = () => {
    if(loaded && !gone && alive() && !document.hidden && box.getClientRects().length && !box.closest('[hidden],[inert],[aria-hidden="true"]') && typeof attentionQueue!=='undefined')attentionQueue.reminderViewed(current);
  };
  window.addEventListener('focus', acknowledge);
  document.addEventListener('visibilitychange', acknowledge);
  const node = (tag, className, text) => { const n = document.createElement(tag); if (className) n.className = className; if (text != null) n.textContent = text; return n; };

  // The unconfirmed-request and duplicate-request prompts, shared by the plain detail and the Signoff-style card.
  function pendingNodes() {
    const out = [];
    for (const attempt of verifiedOwner && remSelf()===verifiedOwner ? remPending(verifiedOwner, initial, opts.project, 'detail') : []) {
      const pending = node('div', 'rem-pending');
      pending.append(node('p', 'rem-note', `Unconfirmed: ${remAttemptLabel(attempt)}`));
      const check = node('button', 'quiet', 'Retry the same request'); check.type='button'; check.disabled=busy;
      check.onclick=()=>void run(attempt.op, {}, attempt); pending.append(check); out.push(pending);
    }
    if (duplicate && verifiedOwner === duplicate.owner && remSelf() === verifiedOwner) {
      const choice=node('div','rem-pending');
      choice.append(node('p','rem-note','This request is unconfirmed. Retry the same request or cancel.'));
      const retry=node('button','quiet','Retry same request');retry.type='button';retry.disabled=busy;
      retry.onclick=()=>{const attempt=duplicate;duplicate=null;void run(attempt.op,{},attempt);};
      const cancel=node('button','quiet','Cancel');cancel.type='button';cancel.disabled=busy;
      cancel.onclick=()=>{duplicate=null;paint();};choice.append(retry,cancel);out.push(choice);
    }
    return out;
  }
  // The Focus review surface shows a due reminder as a Signoff card: the "when" goes in the grey notice line,
  // the actions sit right-aligned and Done is the primary one.
  function paintCard() {
    const r = current, mutable = !gone && remMutable(r);
    const row = node('article', 'sg-row sg-open');
    row.dataset.state = 'pending'; row.dataset.input = '1'; row.dataset.kind = 'acknowledge';
    const detail = node('div', 'sg-detail'), body = node('div', 'sg-detail-body');
    const meta = node('div', 'sg-attention-meta');
    const when = r.state === 'due' ? 'due ' + remFormatTime(r.due_at || r.at)
      : r.state === 'scheduled' ? 'scheduled · ' + remFormatTime(r.next_at || r.at)
      : String(REM_STATES[r.state] || r.state || '').toLowerCase();
    meta.append(node('p', 'sg-notice', ['Reminder', when, r.recurrence ? 'repeats ' + remRepeatNotice(r.recurrence) : ''].filter(Boolean).join(' · ')));
    body.append(meta);
    const extra = [];
    if (r.linked_item && r.link_available !== false) {
      const line = node('p', '', 'Linked: ');
      if (typeof agentOpenRecordReference === 'function') {
        const b = node('button', 'quiet rem-link-open', remLinkText(r.linked_item)); b.type = 'button';
        b.setAttribute('aria-label', 'Open linked ' + remLinkText(r.linked_item));
        b.onclick = () => void Promise.resolve(agentOpenRecordReference(r.linked_item)).catch(() => toast('The linked item could not be opened.'));
        line.append(b);
      } else line.append(remLinkText(r.linked_item));
      extra.push(line);
    } else if (r.link_available === false) extra.push(node('p', 'muted', 'Linked item not available to you.'));
    if (extra.length) { const report = node('div', 'sg-report'); report.append(...extra); const preview = node('div', 'sg-preview'); preview.append(report); body.append(preview); }
    const message = node('p', 'ferr rem-error', error); message.setAttribute('role', 'alert'); message.hidden = !error;
    body.append(message, ...pendingNodes());
    if (gone) body.append(node('p', 'muted', 'This reminder is no longer available.'));
    if (mutable) {
      const actions = node('div', 'sg-actions');
      const add = (label, handler, cls = 'sg-reject', key = label) => { const b = node('button', cls, label); b.dataset.remFocus = key; b.type = 'button'; b.disabled = busy; b.onclick = handler; actions.append(b); return b; };
      add('Tomorrow 9 AM', () => choose(remSnoozeTime('tomorrow')), 'sg-reject', 'tomorrow');
      add('In 1 hour', () => choose(remSnoozeTime('1h')), 'sg-reject', '1h');
      if (r.state === 'due' && r.occurrence_id) {
        const done = add('Done', () => run('schedules_message_dismiss', {occurrence_id: r.occurrence_id}), 'sg-approve sg-primary-action', 'done');
        done.insertAdjacentHTML?.('afterbegin', REM_CHECK);
      }
      body.append(actions);
    }
    detail.append(body); row.append(detail);
    const rows = node('div', 'sg-rows'); rows.append(row);
    const toread = node('section', 'sg-toread'); toread.append(rows);
    const sg = node('div', 'sg'); sg.append(toread);
    const shell = node('div', 'sg-focus sg-body sg-single'); shell.append(sg);
    box.append(shell);
  }

  function paint() {
    const focusKey = box.contains(document.activeElement) ? document.activeElement.dataset.remFocus : null;
    box.replaceChildren();
    if (focusKey) queueMicrotask(() => {
      if (alive() && document.activeElement === document.body) box.querySelector(`[data-rem-focus="${focusKey}"]`)?.focus({preventScroll: true});
    });
    if (opts.reviewLayout) { paintCard(); return; }
    const r = current, mutable = !gone && remMutable(r);
    box.append(node('h2', 'rw-reminder-text rem-text', r.text || 'Reminder'));
    const fields = [['State', REM_STATES[r.state] || r.state || '—']];
    if (r.state === 'due' && r.due_at) fields.push(['Due', remFormatTime(r.due_at, r.recurrence?.timezone)]);
    const next = r.next_at || r.at;
    if (next && !(r.state === 'due' && remSameTime(next, r.due_at)) && (r.state !== 'dismissed' && r.state !== 'cancelled' || !r.next_at))
      fields.push([r.state === 'due' && r.recurrence && r.next_at ? 'Next' : 'Scheduled for', remFormatTime(next, r.recurrence?.timezone)]);
    fields.push(['Repeat', remRecurrenceText(r.recurrence)], ['For', remWho(r)]);
    if (r.time_critical) fields.push(['Priority', 'Time-critical']);
    const list = node('dl', 'rem-fields');
    for (const [label, value] of fields) list.append(node('dt', '', label), node('dd', '', value));
    if (r.linked_item && r.link_available !== false) {
      const open = typeof agentOpenRecordReference === 'function';
      const cell = node('dd', '');
      if (open) {
        const b = node('button', 'quiet rem-link-open', remLinkText(r.linked_item)); b.type = 'button';
        b.setAttribute('aria-label', 'Open linked ' + remLinkText(r.linked_item));
        b.onclick = () => void Promise.resolve(agentOpenRecordReference(r.linked_item)).catch(() => toast('The linked item could not be opened.'));
        cell.append(b);
      } else cell.textContent = remLinkText(r.linked_item);
      list.append(node('dt', '', 'Linked'), cell);
    } else if (r.link_available === false) list.append(node('dt', '', 'Linked'), node('dd', 'muted', 'Not available to you'));
    box.append(list);
    const message = node('p', 'ferr rem-error', error); message.setAttribute('role', 'alert'); message.hidden = !error;
    box.append(message);
    box.append(...pendingNodes());
    if (gone) { box.append(node('p', 'muted', 'This reminder is no longer available.')); return; }
    if (!mutable) return;
    const actions = node('div', 'rem-actions');
    const add = (label, handler, cls = 'quiet', key = label) => { const b = node('button', cls, label); b.dataset.remFocus = key; b.type = 'button'; b.disabled = busy; b.onclick = handler; actions.append(b); return b; };
    if (r.state === 'due' && r.occurrence_id) add('Dismiss', () => run('schedules_message_dismiss', {occurrence_id: r.occurrence_id}), 'primary');
    add('Snooze…', () => { snoozeOpen = !snoozeOpen; paint(); });
    box.append(actions);
    if (snoozeOpen) box.append(snoozePicker());
  }
  function snoozePicker() {
    const picker = node('div', 'rem-snooze');
    picker.append(node('p', 'muted rem-note', current.recurrence ? 'Skips repeats until then, then resumes the schedule.' : 'Returns at the chosen time.'));
    const row = node('div', 'rem-snooze-presets');
    for (const [key, label] of REM_SNOOZES) {
      const b = node('button', 'quiet', label); b.type = 'button'; b.disabled = busy;
      b.onclick = () => choose(remSnoozeTime(key));
      row.append(b);
    }
    picker.append(row);
    const custom = node('div', 'rem-snooze-custom');
    const input = node('input', 'inp'); input.type = 'datetime-local'; input.setAttribute('aria-label', 'Snooze until'); input.value = remInputOf(remSnoozeTime('1h'));
    const go = node('button', 'quiet', 'Snooze'); go.type = 'button'; go.disabled = busy;
    go.onclick = () => choose(remInstant(input.value) || new Date(NaN));
    custom.append(input, go);
    picker.append(custom);
    return picker;
  }
  function choose(date) {
    if (!Number.isFinite(date.getTime()) || date.getTime() <= Date.now()) { error = 'Choose a future date and time.'; paint(); return; }
    void run('schedules_message_snooze', {until: remOffsetISO(remInputOf(date)), ...(current.occurrence_id ? {occurrence_id: current.occurrence_id} : {})});
  }
  // One authorized read repaints the mounted view with the refreshed reminder. Losing access or the source removes the actions
  // at once; any other failure is transient, so the last content stays with the failure shown. Resolves true when refreshed.
  async function reload() {
    let data;
    try {
      data = await remCall(current, 'schedules_get', {schedule_id: remId(current)}, opts.project);
    } catch (failure) {
      if (!alive()) return false;
      if (accessLost(failure) || sourceGone(failure)) { gone = true; paint(); opts.onChange?.(null, 'schedules_get'); }
      else { error = uiFailure(failure, {load: true}); paint(); }
      return false;
    }
    if (!alive()) return false;
    const fresh = remFromResult(data), refreshed = !!fresh;
    if (refreshed) { current = fresh; gone = false; error = ''; loaded = true; }
    paint();
    if(refreshed)acknowledge();
    opts.onChange?.(current, 'schedules_get');
    return refreshed;
  }
  // The key is reused only to retry the identical failed-in-transit request.
  async function run(op, extra, saved = null) {
    if (busy || (!saved && !remMutable(current))) return;
    const args = {reminder_id: remId(current), ...extra};
    busy = true; error = ''; paint();
    try {
      let attempt=saved;
      if (!attempt) {
        const owner=await remVerifiedOwner();
        duplicate=remMatching(owner, current, opts.project, 'detail', op, args) || null;
        if (duplicate) return;
        attempt=await remAttempt(current, opts.project, 'detail', op, args);
        if (attempt.owner !== owner) throw new Error('The owner session changed. Retry.');
      }
      const data = await remSubmitAttempt(attempt);
      snoozeOpen = false;
      if (saved || !data.reminder) await reload(); else current = remNormalize(data.reminder);
      opts.onChange?.(current, op);
    } catch (failure) {
      if (alive()) {
        if (accessLost(failure) || sourceGone(failure)) { gone = true; opts.onChange?.(null, op); }
        else if (remFail(failure)) { if (await reload()) error = 'This reminder changed since you opened it. It was refreshed; check and try again.'; }
        else error = failure.message || uiFailure(failure);
      }
    } finally { busy = false; await refreshPending(); if (alive()) { paint(); acknowledge(); } }
  }
  async function refreshPending() {
    verifiedOwner=null; if (alive()) paint();
    try { verifiedOwner=await remVerifiedOwner(); }
    catch (failure) { error=failure.message; }
    if (alive()) paint();
  }
  const onFocus = () => { verifiedOwner=null; if (alive()) paint(); void refreshPending(); };
  window.addEventListener('focus',onFocus);
  paint(); void refreshPending();
  // A legacy projection lacks the occurrence and recurrence; read the full reminder at once.
  if (remId(current)) void reload();
  return {
    reminder: () => current,
    isBusy: () => busy,
    refresh: reload,
    dispose() { disposed = true; window.removeEventListener('focus',onFocus); window.removeEventListener('focus', acknowledge); document.removeEventListener('visibilitychange', acknowledge); box.remove(); },
  };
}

// A detail dialog for one reminder; closing it never changes the reminder.
function remindersOpenDetail(reminder, opts = {}) {
  return window.focusExpansion.open({title:reminder.text || 'Reminder', mount(host, session) {
    let view, child;
    const surface = host.closest('.agfocus-surface');
    surface?.classList.add('agfocus-review-open', 'agfocus-reminder-open');
    const show = current => {
      session.setTitle(current.text || 'Reminder');
      host.replaceChildren();
      view = remindersDetailMount(host, current, {...opts, reviewLayout:true, onChange:(next, op)=>{ if(next?.text)session.setTitle(next.text);opts.onChange?.(next,op); }});
      session.setBeforeLeave(async () => !view.isBusy());
    };
    show(reminder);
    return () => { view?.dispose(); child?.dispose?.(); surface?.classList.remove('agfocus-review-open', 'agfocus-reminder-open'); opts.onClose?.(); };
  }});
}

// Recovery stays available even if a successful remote dismissal removed the due chip.
function remindersOpenUnconfirmed() {
  return window.focusExpansion.open({title:'Unconfirmed reminder changes', mount(host, session) {
    let disposed=false, busy=false, owner=null, error='', confirming=null;
    const node=(tag,text)=>{const el=document.createElement(tag); if(text != null)el.textContent=text;return el;};
    async function refresh(preserveError=false) {
      owner=null; paint();
      try { owner=await remVerifiedOwner(); if (!preserveError) error=''; }
      catch (failure) { error=failure.message; }
      if (!disposed && session.isCurrent()) paint();
    }
    function paint() {
      if (disposed) return;
      host.replaceChildren();
      if (error) { const message=node('p',error);message.setAttribute('role','alert');host.append(message);
        const retry=node('button','Retry session check');retry.type='button';retry.onclick=()=>void refresh();host.append(retry); }
      if (!owner) { host.append(node('p','Checking the owner session…'));return; }
      const attempts=[...remAttempts.values()].filter(a=>a.owner===owner);
      if (!attempts.length) host.append(node('p','No unconfirmed reminder changes.'));
      for (const attempt of attempts) {
        const row=node('div');row.className='rem-pending';row.append(node('p',remAttemptLabel(attempt)));
        const retry=node('button','Retry same request');retry.type='button';retry.disabled=busy;
        retry.onclick=async()=>{ if(busy)return;busy=true;error='';paint();
          try { await remSubmitAttempt(attempt); if (typeof attentionQueue !== 'undefined') void attentionQueue.refreshSignoffs(); }
          catch (failure) { error=failure.message || 'Could not confirm the reminder change. Retry.'; }
          finally { busy=false;await refresh(true); }
        };
        const forget=node('button',confirming===attempt.identity?'Confirm forget':'Forget');forget.type='button';forget.disabled=busy;
        forget.onclick=async()=>{
          if(confirming!==attempt.identity){confirming=attempt.identity;paint();return;}
          busy=true;paint();
          try { const current=await remVerifiedOwner(); if(current!==attempt.owner)throw new Error('The owner session changed. Retry.');
            remAttempts.delete(attempt.identity);confirming=null;remAttemptChanged(); }
          catch(failure){error=failure.message;} finally{busy=false;await refresh(true);}
        };
        row.append(retry,forget);
        if(confirming===attempt.identity)row.append(node('p','Forget removes only this local reminder of the request; it does not undo any remote change.'));
        host.append(row);
      }
    }
    const onFocus=()=>{owner=null;paint();void refresh();}; window.addEventListener('focus',onFocus);
    session.setBeforeLeave(async()=>!busy);void refresh();
    return ()=>{disposed=true;window.removeEventListener('focus',onFocus);};
  }});
}

// ---------------------------------------------------------------- owner reads (self only)
// The owner's own reminders in every readable scope; never a recipient chosen from the selected agent.
// schedules_list from Global reads every scope; `due` keeps the owner's reminders with an open occurrence (not ended).
async function remindersOwnerList(cursor = null, limit = 100) {
  await loadSession();
  const recipient = remSelf();
  const data = coreData(await post('/root/operations/schedules_list', {shape: 'reminder', due: true, limit, ...(recipient ? {recipient_id: recipient} : {}), ...(cursor ? {cursor} : {})}));
  if (!Array.isArray(data?.schedules)) return data;
  return {reminders: data.schedules.map(remFromSchedule).filter(Boolean), next_cursor: data.next_cursor || null};
}
async function remindersOwnerDue() {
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
  return [...new Map(rows.map(r => [r.reminder_id, r])).values()].sort((a, b) => String(a.due_at || a.at).localeCompare(String(b.due_at || b.at)));
}

// Show each due occurrence once per page session, including reminders already due when the app opens.
// The reminder itself remains due until the owner explicitly handles it in the detail view.
// A time-critical one (the calendar's alerts before each event among them) is urgent: its card stays until it is handled,
// and it sounds and notifies the desktop (js/urgent-alert.js), so a hidden tab keeps polling for it.
const reminderNotifications = (() => {
  const seen = new Set();
  let inflight = null, timer;
  async function poll() {
    if (inflight) return inflight;
    inflight = (async () => {
      // A hidden tab with reminders off for desktop notifications shows only time-critical reminders; the rest wait for the
      // return to the tab, which polls at once.
      const quiet = tabHiddenFor('reminders');
      try {
        for (const reminder of await remindersOwnerDue()) {
          const key = `${remId(reminder)}:${reminder.occurrence_id || reminder.due_at || reminder.at || ''}`;
          const critical = reminder.time_critical === true;
          if (seen.has(key) || (quiet && !critical)) continue;
          seen.add(key);
          const openDue = () => remindersOpenDetail(reminder, {onChange: () => {
            if (typeof attentionQueue !== 'undefined') void attentionQueue.refreshSignoffs();
          }});
          notify({text: reminder.text || 'Reminder due', sub: (critical ? 'Time-critical' : 'Reminder') + ' · due ' + remFormatTime(reminder.due_at || reminder.at), reminder: true, urgent: critical, onDismiss: () => remindersDismissDue(reminder), onClick: openDue,
            actions: [{label: 'In 1 hour', run: () => remindersSnoozeDue(reminder, remSnoozeTime('1h'))},
              {label: 'Tomorrow', run: () => remindersSnoozeDue(reminder, remSnoozeTime('tomorrow'))},
              {label: 'Done', run: () => remindersDismissDue(reminder)}]});
          if (critical && typeof urgentAlert !== 'undefined') urgentAlert.ring({key: 'reminder:' + key, title: 'Time-critical', body: reminder.text || 'Reminder due', tag: 'reminder:' + key, onClick: openDue});
          else if (typeof desktopNotify !== 'undefined') desktopNotify.send({kind: 'reminders', title: 'Reminder', body: reminder.text || 'Reminder due', tag: 'reminder:' + key, onClick: openDue});
        }
      } catch (_) { /* Retry on the next poll without losing seen occurrences. */ }
      finally { inflight = null; clearTimeout(timer); timer = setTimeout(poll, 30000); }
    })();
    return inflight;
  }
  return {start: poll};
})();
if (typeof embeddedAgentPane === 'undefined' || !embeddedAgentPane) {
  reminderNotifications.start();
  onTabBack(() => void reminderNotifications.start(), {focus: false});
}
