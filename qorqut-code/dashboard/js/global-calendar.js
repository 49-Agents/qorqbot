// One time grid over provider calendars; events stay in the provider.
// The developer notes on connecting Google Calendar; linked from the empty Calendar only in Testing mode.
const CALENDAR_GUIDE_URL = 'https://github.com/49-Agents/qorqbot/blob/main/qorqut-code/extensions/google/docs/CALENDAR.md';
const calendarZone = () => SJ_ZONE;
// Navigation and all-day events use literal dates; only timed events are converted to the app zone.
const calendarDateString = date => typeof date === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(date) ? date : sjDate(date);
const calendarAddDays = (date, days) => sjAddDays(calendarDateString(date),days);
const calendarDateFormat = (date, options, locale = 'en-GB') => new Date(calendarDateString(date)+'T12:00:00Z').toLocaleDateString(locale,{...options,timeZone:'UTC'});
const calendarMonthStart = date => calendarDateString(date).slice(0,7)+'-01';
const calendarMonthShift = (month, offset) => new Date(Date.UTC(Number(month.slice(0,4)),Number(month.slice(5,7))-1+offset,1)).toISOString().slice(0,10);
function calendarDayStart(date) {
  const key = calendarDateString(date);
  // Some zones advance their clocks at midnight. Queries start at the first existing minute.
  for (let minute = 0; minute < 1440; minute++) {
    const start = sjInstant(key,Math.floor(minute/60),minute%60);
    if (Number.isFinite(+start)) return start;
  }
  return calendarDayStart(calendarAddDays(key,1)); // A wholly skipped civil date has no timed events.
}
const calendarLocalInput = value => {
  if (!value || value.length === 10) return value || '';
  const parts = sjParts(value);
  return parts ? `${parts.date}T${parts.time}` : '';
};
function calendarInputInstant(value) {
  const match = /^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})$/.exec(value);
  const instant = match ? sjInstant(match[1],Number(match[2]),Number(match[3])) : new Date(NaN);
  if (!Number.isFinite(+instant)) throw new Error(`Choose a valid time in ${calendarZone()}; this time may fall in a daylight-saving gap.`);
  return instant.toISOString();
}
// The last day of a time span given as two local times: a span that ends at midnight does not reach the day it ends on.
function calendarLastDay(start, end) {
  const day = end.slice(0,10);
  return end.startsWith('00:00',11) && day > start.slice(0,10) ? calendarAddDays(day,-1) : day;
}
const calendarTarget = event => ({connection_id:event.connection_id, calendar_id:event.calendar_id, event_id:event.id, revision:event.revision});
const calendarCall = async (operation, args = {}, key) => {
  try { return coreData(await post(`/root/operations/${operation}`, {...args, ...(key ? {idempotency_key:key} : {})})); }
  catch (error) { if (accessLost(error)) { calendarDirectory = null; calendarConnection.forget(); } throw error; }
};
// Calendar names/IDs change much less often than events. Share one short-lived
// directory across views instead of rediscovering every provider on each poll.
// Explicit refresh bypasses it; event reads and all writes still go to the server.
const CALENDAR_DIRECTORY_FRESH_MS = 5 * 60000;
let calendarDirectory = null, calendarDirectoryFlight = null;
function calendarDirectoryLoad(force = false) {
  if (calendarDirectoryFlight) return calendarDirectoryFlight;
  if (!force && calendarDirectory && Date.now() - calendarDirectory.at < CALENDAR_DIRECTORY_FRESH_MS) return Promise.resolve(calendarDirectory.data);
  const flight = calendarDirectoryFlight = calendarCall('calendar_calendars_list').then(data => {
    calendarDirectory = data.errors.length ? null : {data, at:Date.now()};
    calendarConnection.learn(data);
    return data;
  }, error => { calendarDirectory = null; throw error; });
  const clear = () => { if (calendarDirectoryFlight === flight) calendarDirectoryFlight = null; };
  flight.then(clear, clear);
  return flight;
}
// Whether a calendar is connected, as the last calendar list said (its `configured`): 'unknown' until a list answers (and again
// after access is lost), then 'connected' or 'none'. Until a one-click connection exists, every Calendar entry point shows only
// while 'connected', so a new user never meets the Calendar as a dead end. A failed list keeps the last answer. The answer comes
// from the reads that already happen (the attention strip's calendar read, opening the Calendar), plus at most one own read per
// page through `check`, which shares their in-flight read and five-minute directory cache.
const calendarConnection = (() => {
  let state = 'unknown', first = null;
  const listeners = new Set();
  const set = next => {
    if (next === state) return;
    state = next;
    for (const listener of [...listeners]) { try { listener(state); } catch (error) { console.error(error); } }
  };
  return {
    get state() { return state; },
    connected: () => state === 'connected',
    learn: data => set(data?.configured === true ? 'connected' : 'none'),
    forget: () => set('unknown'),
    subscribe(listener) { listeners.add(listener); return () => listeners.delete(listener); },
    // Resolves to the state once the one start-up read has answered or failed; it is never repeated in this page.
    check() {
      if (state !== 'unknown') return Promise.resolve(state);
      first ||= calendarDirectoryLoad().catch(() => {});
      return first.then(() => state);
    },
  };
})();
const calendarTime = (date, timeZone = calendarZone()) => date.toLocaleTimeString([], {hour:'numeric', minute:'2-digit',timeZone});
const calendarDateLabel = (date, now = new Date()) => {
  const key = calendarDateString(date);
  for (const [offset,label] of [[0,'Today'],[1,'Tomorrow'],[-1,'Yesterday']]) {
    if (key === calendarDateString(calendarAddDays(now,offset))) return label;
  }
  return calendarDateFormat(key,{day:'numeric', month:'short'});
};
const calendarEventWhen = event => {
  if (event.start.length === 10) {
    const first = event.start, last = calendarAddDays(event.end,-1);
    return `${calendarDateLabel(first)}${event.start === calendarDateString(last) ? '' : ' – '+calendarDateLabel(last)} · All day`;
  }
  const start = new Date(event.start), end = new Date(event.end);
  return `${calendarDateLabel(start)} · ${calendarTime(start)} – ${calendarDateString(start) === calendarDateString(end) ? '' : calendarDateLabel(end)+' · '}${calendarTime(end)}`;
};
// "9 – 10 AM", "9:30 – 11 AM", "11 AM – 1 PM": the shared period is written once.
const calendarTimeRange = (start, end) => {
  const a = calendarTime(start), b = calendarTime(end), period = value => (/\s?([AP]M)$/i.exec(value) || [])[1];
  if (!period(a) || !period(b)) return `${a} – ${b}`; // 24-hour clocks stay as they are.
  const trim = value => value.replace(/:00(?=\s?[AP]M$)/i,'');
  return period(a) === period(b) ? `${trim(a).replace(/\s?[AP]M$/i,'')} – ${trim(b)}` : `${trim(a)} – ${trim(b)}`;
};
// The toolbar title: "Wednesday 11 November", "11 – 13 November", "30 Nov – 2 Dec"; the year only outside the current one.
function calendarRangeTitle(first, last, today = calendarDateString(new Date())) {
  const year = first.slice(0,4) !== today.slice(0,4) || last.slice(0,4) !== today.slice(0,4) ? {year:'numeric'} : {};
  if (first === last) return calendarDateFormat(first,{weekday:'long',day:'numeric',month:'long',...year});
  if (first.slice(0,7) === last.slice(0,7)) return `${Number(first.slice(8))} – ${calendarDateFormat(last,{day:'numeric',month:'long',...year})}`;
  return `${calendarDateFormat(first,{day:'numeric',month:'short'})} – ${calendarDateFormat(last,{day:'numeric',month:'short',...year})}`;
}
// One colour per calendar, by its place in the list; the stylesheet holds the colours.
const CALENDAR_TONES = 6;
const calendarTone = index => index < 0 ? 'none' : String(index % CALENDAR_TONES);
const calendarChevron = path => `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${path}"/></svg>`;
const CALENDAR_BACK = calendarChevron('m15 18-6-6 6-6'), CALENDAR_ON = calendarChevron('m9 18 6-6-6-6'), CALENDAR_DOWN = calendarChevron('m6 9 6 6 6-6');
// The small month, in the side column and under the title.
const CALENDAR_MONTH_HTML = `<div class="calendar-month-heading"><h2></h2><div><button type="button" class="calendar-icon" data-month-prev aria-label="Previous month">${CALENDAR_BACK}</button><button type="button" class="calendar-icon" data-month-next aria-label="Next month">${CALENDAR_ON}</button></div></div>
        <div class="calendar-month" role="group" aria-label="Choose a date"></div>`;
// Week view starts on Monday, like the mini month.
const calendarWeekStart = date => calendarAddDays(date,-((new Date(calendarDateString(date)+'T12:00:00Z').getUTCDay()+6)%7));

// Personal status is an owner preference over a provider event; it never writes to the provider.
const calendarStatusLabels = {pending:'Pending',completed:'Completed',cancelled:'Cancelled',rescheduled:'Rescheduled'};
const calendarStatusMarks = {
  completed:'<path d="M5 12.5l4.5 4.5L19 7.5"/>', cancelled:'<path d="M6 6l12 12M18 6L6 18"/>',
  rescheduled:'<path d="M20 12a8 8 0 1 1-2.5-5.8"/><path d="M20 4v4.5h-4.5"/>'};
const calendarStatusMark = status => calendarStatusMarks[status] ? `<i class="calendar-status-mark" aria-hidden="true"><svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round">${calendarStatusMarks[status]}</svg></i>` : '';
const calendarIsRecurring = event => !!event.series_id || (event.recurrence?.length || 0) > 0;

// Display-only helpers for the event detail; addresses used for RSVP and identity are never rewritten.
const calendarDisplayAddress = value => String(value ?? '').replace(/^mailto:/i,'');
const calendarGuestLabels = {needsAction:'Awaiting response',accepted:'Accepted',tentative:'Maybe',declined:'Declined'};
const calendarGuestLabel = status => calendarGuestLabels[status] || String(status ?? '');
// Escapes text and links only http(s) URLs that parse; anything else stays plain text.
function calendarLinkify(text) {
  const source = String(text ?? ''); let out = '', last = 0;
  for (const match of source.matchAll(/https?:\/\/[^\s<>"']+/gi)) {
    let label = match[0], trailing = '';
    while (/[.,;:!?)\]]$/.test(label)) { trailing = label.slice(-1)+trailing; label = label.slice(0,-1); }
    let href = null;
    try { const url = new URL(label); if (url.protocol === 'http:' || url.protocol === 'https:') href = url.href; } catch (_) {}
    out += esc(source.slice(last,match.index));
    out += href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>${esc(trailing)}` : esc(match[0]);
    last = match.index+match[0].length;
  }
  return out+esc(source.slice(last));
}
// Human date and time in the app timezone; literal all-day dates never shift.
function calendarWhenParts(event) {
  const day = date => calendarDateFormat(date,{weekday:'short', day:'numeric', month:'short', year:'numeric'},[]);
  if (event.start.length === 10) {
    const first = event.start, last = calendarAddDays(event.end,-1);
    return {date:event.start === calendarDateString(last) ? day(first) : `${day(first)} – ${day(last)}`, time:'All day'};
  }
  const start = new Date(event.start), end = new Date(event.end);
  if (isNaN(start) || isNaN(end)) return {time:calendarEventWhen(event)};
  const zone = new Intl.DateTimeFormat([], {timeZone:calendarZone(),timeZoneName:'short'}).formatToParts(start).find(part => part.type === 'timeZoneName')?.value || '';
  const sameDay = calendarDateString(start) === calendarDateString(end);
  return {date:sameDay ? day(start) : `${day(start)} – ${day(end)}`, time:`${calendarTime(start)} – ${calendarTime(end)}${zone ? ' '+zone : ''}`};
}
function calendarDetailBody(event, calendar, attendee, recurring, statusTarget) {
  const row = (label, value) => value ? `<div class="calendar-meta-row"><dt>${label}</dt><dd>${value}</dd></div>` : '';
  const when = calendarWhenParts(event);
  const meet = event.meet_url && /^https:\/\/meet\.google\.com\//.test(event.meet_url) ? `<a href="${esc(event.meet_url)}" target="_blank" rel="noopener noreferrer">Join Google Meet</a>` : '';
  const where = [event.location ? calendarLinkify(event.location) : '', meet].filter(Boolean).join('<br>');
  const organizer = calendarDisplayAddress(event.organizer);
  const guests = event.attendees || [];
  const recurrence = recurring ? `<p class="muted calendar-recurrence">${event.recurrence_edit_scope === 'series' || event.recurrence.length ? 'Recurring series. Changes here apply to the series.' : 'Occurrence of a recurring event.'}</p>` : '';
  return `<div class="calendar-detail">
      <dl class="calendar-meta">
        ${row('When',`${when.date ? `<span class="calendar-when-date">${esc(when.date)}</span>` : ''}<strong class="calendar-when-time">${esc(when.time)}</strong>`)}
        ${row('Where',where)}
        ${row('Calendar',esc(calendar?.name || ''))}
        ${row('Organizer',esc(organizer))}
        ${row('Invitation',attendee ? esc(calendarGuestLabel(attendee.status)) : '')}
      </dl>
      ${recurrence}
      ${event.description ? `<section class="calendar-about"><h3>About</h3><div class="calendar-description">${calendarLinkify(event.description)}</div></section>` : ''}
      ${guests.length ? `<details class="calendar-guests"><summary>Guests (${guests.length})</summary><ul>${guests.map(a => `<li><span>${esc(calendarDisplayAddress(a.email))}</span><small>${esc(calendarGuestLabel(a.status))}</small></li>`).join('')}</ul></details>` : ''}
      <div class="calendar-personal-status"><span class="calendar-status-label" aria-hidden="true">Your tracking status</span>
        <div class="calendar-status-pills" role="group" aria-label="Your tracking status">${Object.entries(calendarStatusLabels).map(([value,label]) => `<button type="button" class="calendar-status-pill" data-calendar-status-choice="${value}" aria-pressed="false">${label}</button>`).join('')}</div>
        <p class="muted calendar-status-help">Only for you; guests aren’t notified.${statusTarget.occurrence_start ? ` Applies to the ${esc(calendarDateLabel(statusTarget.occurrence_start))} occurrence only.` : ''}</p>
        <p class="calendar-status-note" role="status"></p></div>
      <p class="calendar-detail-error" role="alert"></p></div>`;
}
// connection + calendar + event + occurrence; nonrecurring events use an empty occurrence so moving them keeps the label.
function calendarStatusTarget(event) {
  let occurrence_start = '';
  if (calendarIsRecurring(event) && event.start) occurrence_start = event.start.length === 10 ? event.start : new Date(event.start).toISOString();
  return {connection_id:event.connection_id, calendar_id:event.calendar_id, event_id:event.id, occurrence_start};
}
const calendarStatusKey = t => JSON.stringify([t.connection_id,t.calendar_id,t.event_id,t.occurrence_start]);
const calendarStatusConflict = error => error?.httpStatus === 409 || /conflict|stale|revision|precondition/i.test(String(error?.code || ''));

// One owner-wide cache shared by every mounted Focus pane and Calendar drawer.
const calendarStatuses = (() => {
  const items = new Map(), savedAt = new Map(), listeners = new Set();
  let known = false, denied = false, error = '', epoch = 0, generation = 0, inflight = null;
  const notify = () => [...listeners].forEach(listener => { try { listener(); } catch (e) { console.error(e); } });
  const reset = () => { items.clear(); savedAt.clear(); known = false; generation++; inflight = null; clearEtagCache(); };
  const valid = item => item && typeof item.connection_id === 'string' && typeof item.calendar_id === 'string' && typeof item.event_id === 'string'
    && typeof item.occurrence_start === 'string' && calendarStatusLabels[item.status] && Number.isInteger(item.revision) && item.revision > 0;
  const lost = e => { reset(); denied = true; error = 'Personal statuses are unavailable; sign in again.'; };
  const store = {
    get state() { return {known, denied, error}; },
    get: target => items.get(calendarStatusKey(target)) || null,
    // null means unknown (never loaded), not Pending.
    statusOf(event) { if (!known) return null; return items.get(calendarStatusKey(calendarStatusTarget(event)))?.status || 'pending'; },
    subscribe(listener) { listeners.add(listener); return () => listeners.delete(listener); },
    refresh() {
      if (inflight) return inflight;
      const gen = generation, started = ++epoch;
      const run = (async () => {
        try {
          const data = coreData(await api('/root/calendar-statuses'));
          if (gen !== generation) return;
          if (!Array.isArray(data.items) || !data.items.every(valid)) throw new Error('The server returned an invalid response.');
          const next = new Map(data.items.map(item => [calendarStatusKey(item),item]));
          // A save finished after this read began is newer than the read.
          for (const [key,local] of items) if ((savedAt.get(key) || 0) > started && local.revision > (next.get(key)?.revision || 0)) next.set(key,local);
          items.clear(); next.forEach((item,key) => items.set(key,item));
          known = true; denied = false; error = '';
        } catch (e) {
          if (gen !== generation) return;
          if (accessLost(e)) lost(e);
          else error = known ? `Couldn’t refresh statuses; showing the last known ones. ${e.message}` : `Personal statuses unavailable. ${e.message}`;
        } finally { if (inflight === run) inflight = null; }
        notify();
      })();
      inflight = run; return run;
    },
    async save(target, status, expectedRevision, requestId) {
      const gen = generation;
      let item;
      try {
        item = coreData(await post('/root/calendar-statuses',{...target,status,expected_revision:expectedRevision,request_id:requestId})).item;
      } catch (e) { if (accessLost(e)) { lost(e); notify(); } throw e; }
      if (!valid(item) || calendarStatusKey(item) !== calendarStatusKey(target) || item.status !== status) {
        const bad = new Error('The server returned an invalid response.'); bad.code = 'invalid_response'; throw bad;
      }
      if (gen === generation) {
        const key = calendarStatusKey(item);
        if (item.revision >= (items.get(key)?.revision || 0)) items.set(key,item);
        savedAt.set(key,++epoch); known = true; denied = false; error = '';
        notify();
      }
      return item;
    }};
  return store;
})();
const calendarStatusNotice = () => calendarStatuses.state.error;

// Split a timed event at midnight in the app zone, retaining its position on each day's clock.
function calendarDaySpan(event, day) {
  if (!event.start || event.start.length === 10 || event.status === 'cancelled') return null;
  const start = sjParts(event.start), end = sjParts(event.end), key = calendarDateString(day);
  if (!start || !end || end.date < key || start.date > key || new Date(event.end) <= new Date(event.start)) return null;
  const from = start.date < key ? 0 : start.hour*60 + Number(start.time.slice(3));
  const to = end.date > key ? 1440 : end.hour*60 + Number(end.time.slice(3));
  if (to === 0 && +new Date(event.end) === +calendarDayStart(key)) return null;
  return {event, start:from, end:Math.max(from+1,to)};
}

// Independent overlapping blocks occupy separate lanes; this is display only.
function calendarEventLanes(spans) {
  const result = [], sorted = [...spans].sort((a,b) => a.start-b.start || b.end-a.end);
  let group = [], ends = [], groupEnd = -1;
  const finish = () => { group.forEach(item => result.push({...item, columns:ends.length})); group = []; ends = []; };
  for (const span of sorted) {
    if (span.start >= groupEnd) finish();
    let lane = ends.findIndex(end => end <= span.start);
    if (lane < 0) lane = ends.length;
    ends[lane] = span.end; group.push({...span,lane}); groupEnd = Math.max(groupEnd,span.end);
  }
  finish(); return result;
}

// Retained only in this page session, partitioned by the freshly verified owner.
const calendarAttempts = new Map(), calendarAttemptListeners = new Set();
const calendarAttemptsChanged = () => { for (const fn of [...calendarAttemptListeners]) { try { fn(); } catch (error) { console.error(error); } } };
async function calendarOwner() {
  const session = await loadSession(true);
  if (session?.is_owner !== true || session.principal_kind !== 'human' || typeof session.principal_id !== 'string' || !session.principal_id.trim()) throw new Error('Verify your owner session and try again.');
  return session.principal_id;
}
const calendarDefiniteFailure = error => error?.httpStatus >= 400 && error.httpStatus < 500 && ![408,429].includes(error.httpStatus) && error.code !== 'invalid_response';
const calendarOwnerAttempts = owner => [...calendarAttempts.values()].filter(attempt => attempt.owner === owner);
async function calendarRunAttempt(attempt, refresh) {
  const owner = await calendarOwner();
  if (attempt.owner && attempt.owner !== owner) throw new Error('This request belongs to a different owner session.');
  attempt.owner = owner;
  try {
    if (attempt.operation === 'personal_status') await calendarStatuses.save(attempt.args.target,attempt.args.status,attempt.args.revision,attempt.key);
    else await calendarCall(attempt.operation,attempt.args,attempt.key);
  } catch (error) {
    if (calendarDefiniteFailure(error)) calendarAttempts.delete(attempt.id);
    else calendarAttempts.set(attempt.id,attempt);
    calendarAttemptsChanged();
    if (!calendarDefiniteFailure(error)) error.message = `The outcome is unconfirmed. Review unconfirmed calendar changes to retry the same request. ${error.message || ''}`;
    throw error;
  }
  calendarAttempts.delete(attempt.id); calendarAttemptsChanged();
  if (attempt.operation !== 'personal_status') {
    try { calendarChanged(refresh); } catch (error) { console.error(error); }
  }

}
const calendarAttempt = (operation,args,key,event,calendar) => ({id:newRequestId(),operation,args,key,
  title:event?.title || args.title || 'Untitled event', start:event?.start || args.start || '', calendar:calendar?.name || args.calendar_id || '',
  occurrence:event ? calendarStatusTarget(event).occurrence_start : ''});

async function calendarSubmitAttempt(attempt, refresh, surface) {
  const owner = await calendarOwner();
  if (attempt.owner && attempt.owner !== owner) throw new Error('Owner session changed. Try again.');
  attempt.owner = owner;
  const previous = calendarOwnerAttempts(owner).find(old => old.operation === attempt.operation && old.occurrence === attempt.occurrence && JSON.stringify(old.args) === JSON.stringify(attempt.args));
  if (previous) {
    const choice = await surface.chooseAttempt();
    if (choice === 'cancel') return false;
    if (choice === 'retry') { await calendarRunAttempt(previous,refresh); return true; }
  }
  await calendarRunAttempt(attempt,refresh);
  return true;
}

// A provider write invalidates every mounted calendar view and the shared excerpt cache.
const calendarChanges = new Set();
function calendarChanged(refresh) {
  for (const listener of [...calendarChanges]) { try { listener(); } catch (error) { console.error(error); } }
  refresh?.();
}

// Each pane owns its navigation and lifecycle; embedding never changes the route.
function calendarMount(host, {isCurrent = () => true} = {}) {
  let calendarDate = calendarDateString(new Date()), calendarViewDays = 1, calendarGeneration = 0, active = true, repaint = () => {};
  let calendarMonth = calendarMonthStart(calendarDate), dispose = () => {}, scrollKey = '', scrollTop = 0;
  const render = async () => {
    // The hour grid element is rebuilt with the page; carry its scroll across refreshes of the same range.
    const oldGrid = $('.calendar-week',host);
    if (oldGrid) scrollTop = oldGrid.scrollTop;
    dispose();
    const generation = ++calendarGeneration;
    const countForWidth = () => host.clientWidth <= 600 ? 1 : calendarViewDays;
    const count = countForWidth();
    const first = count === 7 ? calendarWeekStart(calendarDate) : calendarDate, zone = calendarZone();
    const last = calendarAddDays(first,count), dates = Array.from({length:count},(_,i) => calendarAddDays(first,i));
    const views = [[1,'Day'],[7,'Week']];
    host.innerHTML = `<section class="pane calendar-page" aria-label="Calendar" style="--calendar-columns:${count}">
      <header class="calendar-toolbar"><div class="calendar-title"><button type="button" class="calendar-icon calendar-rail-toggle" data-calendar-rail-toggle aria-label="Hide the month and calendars" title="Hide the month and calendars" aria-expanded="true"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/></svg></button><h1 class="calendar-range"><button type="button" data-calendar-title aria-haspopup="dialog" aria-expanded="false" title="Choose a date"><span></span>${CALENDAR_DOWN}</button></h1><time class="calendar-clock" aria-label="Current time"></time></div>
        <div class="calendar-controls">
          <div class="calendar-nav"><button type="button" class="calendar-icon" data-calendar-prev aria-label="Previous days">${CALENDAR_BACK}</button><button type="button" class="calendar-icon" data-calendar-next aria-label="Next days">${CALENDAR_ON}</button></div>
          <div class="seg calendar-view" role="group" aria-label="Calendar view">${views.map(([days,label]) => `<button type="button" data-calendar-view="${days}" aria-pressed="${days === calendarViewDays}">${label}</button>`).join('')}</div>
          <button type="button" class="btn-line btn-sm" data-calendar-unconfirmed hidden>Unconfirmed changes</button>
        </div></header>
      <div class="calendar-layout"><aside class="calendar-sidebar" aria-label="Calendar navigation">
        ${CALENDAR_MONTH_HTML}<div class="calendar-sources"><h2>Calendars</h2><div></div></div>
      </aside><div class="calendar-rail-split" role="separator" aria-orientation="vertical" aria-label="Resize the calendar sidebar" tabindex="0" title="Drag to resize; double-click to reset"></div><main class="calendar-main">
        <div class="calendar-status" role="status">Loading calendars…</div><div class="calendar-dayheads"></div><div class="calendar-all-day" hidden></div><div class="calendar-week" aria-label="Hourly calendar grid"></div><div class="calendar-more"></div>
      </main></div></section>`;
    const page = $('.calendar-page',host);
    const sizePage = () => {
      // The mini month stays down to the width where the grid goes to one day; a drag never widens it past the grid's 380px.
      page.classList.toggle('calendar-compact',host.clientWidth <= 600);
    };
    sizePage();
    calendarRailSplit(page);
    // The month and calendars column hides with its button, or on choosing Week, and the days take its room.
    const railToggle = $('[data-calendar-rail-toggle]',page);
    const paintRail = () => {
      const hidden = calendarRailHidden.get();
      page.classList.toggle('calendar-rail-hidden',hidden);
      const label = hidden ? 'Show the month and calendars' : 'Hide the month and calendars';
      railToggle.setAttribute('aria-expanded',String(!hidden)); railToggle.setAttribute('aria-label',label); railToggle.title = label;
    };
    railToggle.onclick = () => { calendarRailHidden.set(!calendarRailHidden.get()); paintRail(); };
    paintRail();
    const current = () => active && page.isConnected && generation === calendarGeneration && isCurrent();
    const reviewButton = $('[data-calendar-unconfirmed]',page);
    let recoveryGeneration = 0;
    const updateUnconfirmed = async () => {
      const check = ++recoveryGeneration;
      try { const owner = await calendarOwner(); if (current() && check === recoveryGeneration) reviewButton.hidden = !calendarOwnerAttempts(owner).length; }
      catch (_) { if (current() && check === recoveryGeneration) reviewButton.hidden = true; }
    };
    reviewButton.onclick = () => calendarReviewOpen(reviewButton);
    calendarAttemptListeners.add(updateUnconfirmed);
    dispose = () => { calendarAttemptListeners.delete(updateUnconfirmed); };
    void updateUnconfirmed();
    const reload = () => { if (current()) return render(); };
    const chooseDate = date => { calendarDate = date; calendarMonth = calendarMonthStart(date); reload(); };
    const paintDates = () => {
      const today = calendarDateString(new Date());
      $('.calendar-range span',page).textContent = calendarRangeTitle(first,calendarAddDays(last,-1),today);
      $('.calendar-dayheads',page).innerHTML = '<span></span>'+dates.map(date => `<div class="calendar-dayhead${date === today ? ' is-today' : ''}"><span class="calendar-dayhead-name">${esc(calendarDateFormat(date,{weekday:'short'}))}</span><span class="calendar-dayhead-num">${Number(date.slice(8))}</span></div>`).join('');
      // A day chosen in the side column opens that day on its own.
      paintMonth($('.calendar-sidebar',page),calendarMonth,date => { calendarViewDays = 1; chooseDate(date); });
      monthPop?.paint();
    };
    const paintMonth = (box,shown,choose) => {
      const today = calendarDateString(new Date()), month = $('.calendar-month',box);
      $('.calendar-month-heading h2',box).textContent = calendarDateFormat(shown,{month:'long',...(shown.slice(0,4) === today.slice(0,4) ? {} : {year:'numeric'})});
      const offset = (new Date(shown+'T12:00:00Z').getUTCDay()+6)%7, total = Number(calendarAddDays(calendarMonthShift(shown,1),-1).slice(8));
      month.innerHTML = ['M','T','W','T','F','S','S'].map(day => `<span class="calendar-weekday">${day}</span>`).join('') + (offset ? `<span style="grid-column:span ${offset}"></span>` : '') +
        Array.from({length:total},(_,i) => { const date = calendarAddDays(shown,i);
          const inRange = day => day >= first && day < last, column = (offset+i)%7;
          const kind = [date === today ? 'is-today' : '', ...(inRange(date) ? ['in-range',
            ...(i === 0 || column === 0 || !inRange(calendarAddDays(date,-1)) ? ['range-start'] : []),
            ...(i === total-1 || column === 6 || !inRange(calendarAddDays(date,1)) ? ['range-end'] : [])] : [])].join(' ');
          return `<button type="button" class="calendar-monthday${kind ? ' '+kind : ''}" data-calendar-date="${date}" aria-label="${esc(calendarDateLabel(date))}" aria-pressed="${inRange(date)}">${i+1}</button>`;
        }).join('');
      month.querySelectorAll('button').forEach(button => button.onclick = () => choose(button.dataset.calendarDate));
    };
    // The title opens the small month, in both views and on a phone. A day chosen there, or Today, goes to it in the open view.
    const title = $('[data-calendar-title]',page);
    let monthPop = null;
    const openMonth = () => {
      const box = document.createElement('div');
      box.className = 'calendar-month-pop'; box.setAttribute('role','dialog'); box.setAttribute('aria-label','Choose a date');
      box.innerHTML = `${CALENDAR_MONTH_HTML}<button type="button" class="calendar-month-today" data-month-today><strong>Today</strong><span></span></button>`;
      let shown = calendarMonthStart(calendarDate);
      const go = date => { monthPop.close(); chooseDate(date); $('[data-calendar-title]',host)?.focus({preventScroll:true}); };
      const paint = () => {
        paintMonth(box,shown,go);
        $('.calendar-month-today span',box).textContent = calendarDateFormat(new Date(),{weekday:'short',day:'numeric',month:'long'});
      };
      const outside = event => { if (!box.contains(event.target) && !title.contains(event.target)) monthPop.close(); };
      const close = () => {
        monthPop = null; box.remove(); title.setAttribute('aria-expanded','false');
        document.removeEventListener('pointerdown',outside,true); document.removeEventListener('focusin',outside,true);
      };
      for (const [selector,offset] of [['[data-month-prev]',-1],['[data-month-next]',1]]) $(selector,box).onclick = () => { shown = calendarMonthShift(shown,offset); paint(); };
      $('[data-month-today]',box).onclick = () => go(calendarDateString(new Date()));
      box.onkeydown = event => { if (event.key === 'Escape') { event.stopPropagation(); close(); title.focus(); } };
      monthPop = {paint,close}; paint();
      title.setAttribute('aria-expanded','true'); $('.calendar-title',page).append(box);
      document.addEventListener('pointerdown',outside,true); document.addEventListener('focusin',outside,true);
      $('.calendar-monthday.in-range',box)?.focus({preventScroll:true});
    };
    title.onclick = () => { if (monthPop) monthPop.close(); else openMonth(); };
    page.querySelectorAll('[data-calendar-view]').forEach(button => button.onclick = () => { calendarViewDays = Number(button.dataset.calendarView); if (calendarViewDays === 7) calendarRailHidden.set(true); reload(); });
    $('[data-calendar-prev]',page).onclick = () => chooseDate(calendarAddDays(first,-count));
    $('[data-calendar-next]',page).onclick = () => chooseDate(last);
    for (const [selector,offset] of [['[data-month-prev]',-1],['[data-month-next]',1]]) $(selector,$('.calendar-sidebar',page)).onclick = () => {
      calendarMonth = calendarMonthShift(calendarMonth,offset); paintDates();
    };
    paintDates();
    let clockDay = calendarDateString(new Date()), clockTimer, observer, gridHours = null;
    const placeNow = () => { if (gridHours) calendarPlaceNow(page,gridHours.startHour,gridHours.endHour); };
    // The whole day fits the grid's height: 24 hours share it, never below a readable floor (then the grid scrolls).
    const fitHour = () => { const grid = $('.calendar-week',page); return grid ? Math.max(CALENDAR_MIN_HOUR,Math.floor((grid.clientHeight-CALENDAR_GRID_PAD)/24)) : 64; };
    let paintedHour = 0;
    const syncScrollbar = () => { const grid = $('.calendar-week',page); page.style.setProperty('--calendar-scrollbar',(grid.offsetWidth-grid.clientWidth)+'px'); };
    const cleanup = () => { clearInterval(clockTimer); observer?.disconnect(); };
    const disposeReview = dispose;
    dispose = () => { cleanup(); monthPop?.close(); disposeReview(); };
    const tick = () => {
      if (!current()) { cleanup(); return; }
      if (zone !== calendarZone()) { reload(); return; }
      const now = new Date(), clock = $('.calendar-clock',page); clock.dateTime = now.toISOString(); clock.textContent = calendarTime(now); clock.title = zone;
      placeNow();
      const day = calendarDateString(now); if (day !== clockDay) { clockDay = day; paintDates(); }
    };
    tick(); clockTimer = setInterval(tick,1000);
    observer = new ResizeObserver(() => { if (!current()) cleanup(); else { sizePage(); if (countForWidth() !== count) reload(); else { if (fitHour() !== paintedHour) repaint?.(); syncScrollbar(); } } });
    observer.observe(host);
    observer.observe($('.calendar-week',page)); // The all-day row appearing changes the grid's height too.

    const status = $('.calendar-status',page), allEvents = [], failures = new Map();
    let calendars = [], loading = true, fixedMessage = '', unconnected = false, failed = false;
    const eventButton = (event,allDay) => calendarEventButton(event,calendars,reload,allDay);
    const paint = () => {
      if (!current()) return;
      status.textContent = fixedMessage || [...failures.values(),calendarStatusNotice()].filter(Boolean).join(' · ') || (loading ? 'Loading events…' : '');
      // No calendar yet: the developer guide is offered only in Testing mode; nobody else is sent to it.
      if (unconnected && fixedMessage && typeof testingModeEnabled === 'function' && testingModeEnabled()) status.insertAdjacentHTML('beforeend', ` <a href="${CALENDAR_GUIDE_URL}" target="_blank" rel="noopener noreferrer">Calendar guide</a>`);
      if (failed || failures.size) {
        const again = document.createElement('button'); again.type = 'button'; again.className = 'btn-line btn-sm'; again.textContent = 'Try again'; again.onclick = reload;
        status.append(again);
      }
      paintedHour = fitHour();
      gridHours = calendarPaintGrid(page,dates,allEvents,eventButton,paintedHour);
      placeNow(); syncScrollbar();
    };
    repaint = paint;
    paint();
    // The day normally fits without scrolling. On a very short window (hour at its floor): about 7 AM at the top,
    // or the current time in view late in the day, on a range's first render; the same range keeps its scroll.
    const grid = $('.calendar-week',page), key = first+'/'+count;
    if (key === scrollKey) grid.scrollTop = scrollTop;
    else {
      scrollKey = key;
      const now = sjParts(new Date()), hour = parseFloat(page.style.getPropertyValue('--calendar-hour')) || 64;
      const late = now && dates.includes(now.date) && now.hour >= 17;
      grid.scrollTop = late ? Math.max(0,(now.hour*60+Number(now.time.slice(3)))/60*hour - grid.clientHeight/2) : 7*hour;
    }
    void calendarStatuses.refresh();
    try {
      const result = await calendarDirectoryLoad();
      if (!current()) return;
      calendars = result.calendars;
      result.errors.forEach(e => failures.set(e.connection_id,`${e.connection_id}: ${e.message}`));
      $('.calendar-sources > div',page).innerHTML = calendars.map((calendar,index) => `<div class="calendar-source" data-calendar-tone="${calendarTone(index)}"><span class="calendar-dot" aria-hidden="true"></span><span class="calendar-source-name">${esc(calendar.name)}</span><span class="calendar-source-provider">${esc(calendar.provider_name || calendar.provider || '')}</span></div>`).join('');
      if (!result.configured) { fixedMessage = 'No calendar connected yet.'; unconnected = true; paint(); return; }
      await Promise.all(calendars.map(async calendar => {
        let cursor, more;
        const failureKey = `${calendar.connection_id}:${calendar.id}`;
        const load = async () => {
          if (more) more.disabled = true;
          try {
            const result = await calendarCall('calendar_events_list',{connection_id:calendar.connection_id,calendar_id:calendar.id,
              start:calendarDayStart(first).toISOString(),end:calendarDayStart(last).toISOString(),limit:200,...(cursor ? {cursor} : {})});
            if (!current()) return;
            result.events.forEach(event => { const index = allEvents.findIndex(old => calendarStatusKey(calendarStatusTarget(old)) === calendarStatusKey(calendarStatusTarget(event))); if (index < 0) allEvents.push(event); else allEvents[index] = event; });
            cursor = result.next_cursor; failures.delete(failureKey);
            if (!more) { more = document.createElement('button'); more.type = 'button'; more.className = 'btn-line btn-sm'; more.onclick = load; $('.calendar-more',page).append(more); }
            more.textContent = `Load more from ${calendar.name}`; more.hidden = !cursor; more.disabled = false;
          } catch (error) { if (current()) { failures.set(failureKey,`${calendar.name}: ${error.message}`); if (more) more.disabled = false; } }
          paint();
        };
        await load();
      }));
      loading = false; paint();
    } catch (error) { if (current()) { fixedMessage = error.message; failed = true; paint(); } }
  };
  const unsubscribe = calendarStatuses.subscribe(() => { if (active) repaint(); });
  const changed = () => { if (active && isCurrent()) void render(); };
  calendarChanges.add(changed);
  void render();
  return () => { active = false; calendarChanges.delete(changed); unsubscribe(); dispose(); };
}

function calendarEventButton(event, calendars, refresh, allDay = false) {
  const calendarIndex = calendars.findIndex(c => c.id === event.calendar_id && c.connection_id === event.connection_id), calendar = calendars[calendarIndex], pending = event.attendees?.some(a => calendar?.organizers?.some(email => email.toLowerCase() === a.email.toLowerCase()) && a.status === 'needsAction');
  const button = document.createElement('button'); button.type = 'button';
  const personal = calendarStatuses.statusOf(event), shown = personal && personal !== 'pending' ? personal : '';
  button.className = `calendar-event${allDay ? ' calendar-all-day-event' : ''}${shown ? ` calendar-status-${shown}` : ''}`;
  const when = allDay ? 'All day' : `${calendarTime(new Date(event.start))} – ${calendarTime(new Date(event.end))}`;
  const label = `${event.title || 'Untitled event'} · ${when} · ${calendar?.name || ''}${pending ? ' · Invitation' : ''}${shown ? ` · ${calendarStatusLabels[shown]}` : ''}`;
  button.setAttribute('aria-label',label); button.title = label;
  button.dataset.calendarTone = calendarTone(calendarIndex);
  button.innerHTML = `${calendarStatusMark(shown)}<strong>${esc(event.title || 'Untitled event')}</strong>`;
  button.onclick = () => calendarOpen(event,calendars,refresh,event,button); return button;
}

// Whether the month and calendars column is hidden, kept in this browser.
const calendarRailHidden = (() => {
  const key = 'qorqbot.calendarRailHidden';
  let hidden = false;
  try { hidden = localStorage.getItem(key) === '1'; } catch (_) { /* shown */ }
  return {get: () => hidden, set: value => { hidden = !!value; try { localStorage.setItem(key, hidden ? '1' : '0'); } catch (_) { /* memory only */ } }};
})();
// The border between the sidebar and the days: drag (or arrow keys) to resize, double-click to reset; kept in this browser.
const CALENDAR_RAIL = {key: 'qorqbot.calendarRail', base: 208, min: 180, max: 480};
function calendarRailSplit(page) {
  const layout = $('.calendar-layout',page), handle = $('.calendar-rail-split',page);
  if (!layout || !handle) return;
  const clamp = w => Math.round(Math.max(CALENDAR_RAIL.min,Math.min(CALENDAR_RAIL.max,(layout.clientWidth || Infinity) - 380,w)));
  const apply = w => { layout.style.setProperty('--calendar-rail',w+'px'); handle.setAttribute('aria-valuenow',String(w)); return w; };
  const keep = w => { try { localStorage.setItem(CALENDAR_RAIL.key,String(w)); } catch (_) { /* memory only */ } };
  let saved = CALENDAR_RAIL.base;
  try { const n = Number(localStorage.getItem(CALENDAR_RAIL.key)); if (n) saved = clamp(n); } catch (_) { /* default */ }
  let width = apply(saved);
  handle.setAttribute('aria-valuemin',String(CALENDAR_RAIL.min)); handle.setAttribute('aria-valuemax',String(CALENDAR_RAIL.max));
  handle.onpointerdown = event => {
    if (event.button !== 0) return;
    event.preventDefault();
    const startX = event.clientX, startW = width;
    handle.setPointerCapture(event.pointerId); page.classList.add('calendar-rail-resizing');
    handle.onpointermove = move => { width = apply(clamp(startW + move.clientX - startX)); };
    handle.onpointerup = handle.onpointercancel = () => {
      handle.onpointermove = handle.onpointerup = handle.onpointercancel = null;
      page.classList.remove('calendar-rail-resizing'); keep(width);
    };
  };
  handle.ondblclick = () => { width = apply(CALENDAR_RAIL.base); keep(width); };
  handle.onkeydown = event => {
    const step = event.shiftKey ? 40 : 10, d = {ArrowLeft: -step, ArrowRight: step}[event.key];
    if (!d) return;
    event.preventDefault(); width = apply(clamp(width + d)); keep(width);
  };
}

const CALENDAR_MIN_HOUR = 16, CALENDAR_GRID_PAD = 20, CALENDAR_MIN_EVENT = 15; // px: smallest hour row; grid padding plus the day's bottom border
function calendarPaintGrid(page, dates, allEvents, eventButton, hourHeight = 64) {
  page.style.setProperty('--calendar-hour',hourHeight+'px');
  page.classList.toggle('calendar-tight-hours',hourHeight < 40); // No half-hour lines on small rows.
  const spans = dates.map(day => calendarEventLanes(allEvents.map(event => calendarDaySpan(event,day)).filter(Boolean)));
  const startHour = 0, endHour = 24; // The whole day, always.
  page.style.setProperty('--calendar-hours',endHour-startHour);
  const grid = $('.calendar-week',page);
  // Axis labels are wall-clock hours, including the skipped/repeated hour on DST transition days.
  grid.innerHTML = `<div class="calendar-axis">${Array.from({length:endHour-startHour},(_,i) => (hourHeight < 22 && i % 2) ? '' : `<span class="calendar-tick" style="top:${i*hourHeight}px">${esc(calendarTime(new Date(Date.UTC(2000,0,1,startHour+i)),'UTC').replace(/:00(?=\s?[AP]M$)/i,''))}</span>`).join('')}</div>`;
  const allDayRow = $('.calendar-all-day',page); allDayRow.innerHTML = '<span class="calendar-all-day-label">All day</span>'; let hasAllDay = false;
  dates.forEach((date,index) => {
    const key = calendarDateString(date), column = document.createElement('section'); column.className = 'calendar-day'; column.dataset.calendarDay = key;
    column.setAttribute('aria-label',calendarDateFormat(date,{weekday:'long',day:'numeric',month:'long'}));
    for (const span of spans[index]) {
      const button = eventButton(span.event), height = (span.end-span.start)/60*hourHeight;
      button.style.top = `${(span.start/60-startHour)*hourHeight}px`; button.style.height = `${Math.max(height,CALENDAR_MIN_EVENT)}px`; // A short event stays readable.
      button.style.left = `calc(${span.lane/span.columns*100}% + 3px)`; button.style.width = `calc(${100/span.columns}% - 6px)`;
      if (height < 40) button.classList.add('calendar-short-event');
      if (height < 20) button.classList.add('calendar-tiny-event'); // A single squeezed line.
      if (height >= 80) button.classList.add('calendar-tall-event'); // Room for a two-line title.
      // Title first; the time when a second line fits; the place when a third does.
      if (height >= 40) { const time = document.createElement('span'); time.className = 'calendar-event-time'; time.textContent = calendarTimeRange(new Date(span.event.start),new Date(span.event.end)); button.append(time); }
      if (height >= 60 && span.event.location) { const where = document.createElement('span'); where.className = 'calendar-event-where'; where.textContent = span.event.location; button.append(where); }
      column.append(button);
    }
    grid.append(column);
    const allDayCell = document.createElement('div'); allDayCell.className = 'calendar-all-day-cell';
    allEvents.filter(event => event.status !== 'cancelled' && event.start?.length === 10 && event.start <= key && key < event.end)
      .forEach(event => { hasAllDay = true; allDayCell.append(eventButton(event,true)); });
    allDayRow.append(allDayCell);
  });
  allDayRow.hidden = !hasAllDay;
  return {startHour,endHour};
}

// A red line across today's column at the current time in the app zone, while that time is on the grid.
function calendarPlaceNow(page, startHour, endHour) {
  const parts = sjParts(new Date()), hourHeight = parseFloat(page.style.getPropertyValue('--calendar-hour')) || 64;
  page.querySelectorAll('.calendar-now').forEach(line => { if (line.parentElement?.dataset.calendarDay !== parts?.date) line.remove(); });
  const column = parts && page.querySelector(`.calendar-day[data-calendar-day="${parts.date}"]`);
  const minutes = parts ? parts.hour*60 + Number(parts.time.slice(3)) : -1;
  if (!column || minutes < startHour*60 || minutes > endHour*60) { column?.querySelector('.calendar-now')?.remove(); return; }
  let line = column.querySelector('.calendar-now');
  if (!line) { line = document.createElement('div'); line.className = 'calendar-now'; line.setAttribute('aria-hidden','true'); column.append(line); }
  line.style.top = `${(minutes/60-startHour)*hourHeight}px`;
}

// Calendar events for the shared attention strip, read from a week back to two hours ahead. An event joins the strip one
// hour before it starts (an all-day event at the start of its day) and leaves it two hours after it ends (an all-day event
// two hours after its last day), or earlier when the owner discards it. The strip filters on `appear` and `retire`, so one
// read serves every repaint. Provider events are never changed by discarding.
const CALENDAR_QUEUE_LEAD_MS = 3600000, CALENDAR_QUEUE_BACK_MS = 7 * 86400000, CALENDAR_QUEUE_AHEAD_MS = 2 * 3600000;
const CALENDAR_QUEUE_RETIRE_MS = 2 * 3600000;
// The key leads with the event's date in the app zone so the server can retire old discards without reading a provider.
const calendarQueueKey = event => `calendar:${event.start.length === 10 ? event.start : calendarDateString(new Date(event.start))}:${JSON.stringify([event.connection_id,event.calendar_id,event.id,event.start])}`;
const calendarQueueAppears = event => event.start.length === 10 ? +calendarDayStart(event.start) : +new Date(event.start) - CALENDAR_QUEUE_LEAD_MS;
// An all-day event's end is the exclusive day after it; an event without an end retires from its start.
const calendarQueueRetires = event => CALENDAR_QUEUE_RETIRE_MS + (event.start.length === 10
  ? +calendarDayStart(typeof event.end === 'string' && event.end.length === 10 ? event.end : calendarAddDays(event.start,1))
  : +new Date(typeof event.end === 'string' ? event.end : event.start));
async function calendarQueueLoad(now = Date.now()) {
  const start = new Date(now - CALENDAR_QUEUE_BACK_MS).toISOString(), end = new Date(now + CALENDAR_QUEUE_AHEAD_MS).toISOString();
  const result = await calendarDirectoryLoad();
  const calendars = result.calendars, events = [], errors = result.errors.map(e => `${e.connection_id}: ${e.message}`);
  await Promise.all(calendars.map(async calendar => {
    let cursor;
    try {
      do {
        const page = await calendarCall('calendar_events_list',{connection_id:calendar.connection_id,calendar_id:calendar.id,start,end,limit:200,...(cursor ? {cursor} : {})});
        events.push(...page.events); cursor = page.next_cursor;
      } while (cursor);
    } catch (error) {
      if (accessLost(error)) throw error;
      errors.push(`${calendar.name}: ${error.message}`);
    }
  }));
  const rows = new Map();
  for (const event of events) {
    if (event.status === 'cancelled' || typeof event.start !== 'string') continue;
    const appear = calendarQueueAppears(event);
    if (!Number.isFinite(appear)) continue;
    const key = calendarQueueKey(event), calendar = calendars.find(c => c.id === event.calendar_id && c.connection_id === event.connection_id);
    rows.set(key, {key, event, appear, retire:calendarQueueRetires(event), label:`${event.title || 'Untitled event'} · ${calendarEventWhen(event)}${calendar?.name ? ' · ' + calendar.name : ''}`});
  }
  const items = [...rows.values()].sort((a,b) => a.appear - b.appear || a.key.localeCompare(b.key));
  return {items, calendars, configured:result.configured, errors};
}

// Calendar content owns one Focus expansion and replaces its children for nested work.
async function calendarSurface(title, origin, mount) {
  if (!window.focusExpansion?.open) { say('This cannot be opened here.', {at:origin,error:true}); return null; }
  return window.focusExpansion.open({title, mount(host, session) {
    let disposed = false, busy = 0, dirty = () => false, cleanup = () => {}, prompt = null;
    const leave = () => {
      if (busy || disposed) return false;
      if (!dirty()) return true;
      if (prompt) return false;
      const box = document.createElement('div');
      box.className = 'calendar-leave-choice'; box.setAttribute('role','group');
      box.setAttribute('aria-label','Unsaved calendar changes');
      const message = document.createElement('p'); message.textContent = 'Discard your unsaved changes?';
      const keep = document.createElement('button'); keep.type = 'button'; keep.className = 'btn-main btn-sm'; keep.textContent = 'Keep editing';
      const discard = document.createElement('button'); discard.type = 'button'; discard.className = 'btn-line btn-sm'; discard.textContent = 'Discard changes';
      box.append(message,keep,discard);
      const content = host.firstElementChild, previousFocus = document.activeElement;
      if (content) content.inert = true;
      host.append(box);
      let resolve; const promise = new Promise(done => { resolve = done; });
      const finish = accepted => { if (!prompt) return; prompt = null; box.remove(); if (content) content.inert = false; if (accepted) dirty = () => false; else if (previousFocus?.isConnected && content?.contains(previousFocus)) previousFocus.focus(); resolve(accepted); };
      prompt = {promise, finish}; keep.onclick = () => finish(false); discard.onclick = () => finish(true); keep.focus();
      return promise;
    };
    session.setBeforeLeave(leave);
    const surface = {
      session,
      current: () => !disposed && session.isCurrent(),
      setDirty: fn => { dirty = fn; },
      async show(spec) {
        cleanup(); cleanup = () => {}; dirty = () => false;
        if (!surface.current()) return;
        session.setTitle(spec.title);
        host.innerHTML = `<section class="calendar-focus-content"><div class="calendar-focus-body">${spec.body}</div><div class="mfoot calendar-focus-actions"></div></section>`;
        const el = host.firstElementChild, footer = $('.mfoot',el);
        for (const action of spec.actions || []) {
          const button = document.createElement('button'); button.type = 'button';
          button.textContent = action.label; button.className = action.primary ? 'primary' : 'btn-line';
          button.onclick = async () => {
            if (busy) return;
            let next = false;
            if (!action.navigation) busy++;
            try { await action.onClick(() => { next = true; },el); }
            finally { if (!action.navigation) busy--; }
            if (next && surface.current()) await spec.onBack();
          };
          footer.append(button);
        }
        cleanup = spec.onOpen?.(el) || (() => {});
      },
      async back(callback) { if (await leave() && surface.current()) await callback(); },
      async chooseAttempt() {
        return new Promise(resolve => {
          const content = host.firstElementChild, box = document.createElement('div'); box.className = 'calendar-leave-choice'; box.setAttribute('role','group'); box.setAttribute('aria-label','Unconfirmed matching calendar change');
          const text = document.createElement('p'); text.textContent = 'A matching calendar change is unconfirmed. Retry the original request or cancel.';
          const review = document.createElement('button'); review.type = 'button'; review.className = 'btn-main btn-sm'; review.textContent = 'Retry same request';
          const cancel = document.createElement('button'); cancel.type = 'button'; cancel.className = 'btn-line btn-sm'; cancel.textContent = 'Cancel';
          const finish = value => { box.remove(); if (content) content.inert = false; resolve(value); };
          review.onclick = () => finish('retry'); cancel.onclick = () => finish('cancel');
          box.append(text,review,cancel); if (content) content.inert = true; host.append(box); review.focus();
        });
      },
      async review(onBack = null) {
        let owner;
        try { owner = await calendarOwner(); } catch (error) { say(error.message, {at:host,error:true}); return; }
        if (!surface.current()) return;
        const content = host.firstElementChild, panel = document.createElement('section');
        panel.className = 'calendar-recovery'; panel.setAttribute('aria-label','Unconfirmed calendar changes');
        const title = document.createElement('h2'); title.textContent = 'Unconfirmed calendar changes'; panel.append(title);
        const note = document.createElement('p'); note.textContent = 'These changes may already have happened. Retry only the same request, or forget its local reminder.'; panel.append(note);
        const list = document.createElement('div'); panel.append(list);
        const sessionRetry = document.createElement('button'); sessionRetry.type = 'button'; sessionRetry.className = 'btn-line btn-sm'; sessionRetry.textContent = 'Retry owner session'; sessionRetry.hidden = true; panel.append(sessionRetry);
        const back = document.createElement('button'); back.type = 'button'; back.className = 'btn-line btn-sm'; back.textContent = 'Back'; panel.append(back);
        let panelActive = true, verification = 0;
        const finish = () => { panelActive = false; verification++; window.removeEventListener('focus',reverify); panel.remove(); if (content) content.inert = false; back.onclick = null; onBack?.(); };
        session.onDispose(() => { panelActive = false; verification++; window.removeEventListener('focus',reverify); });
        back.onclick = finish;
        if (content) content.inert = true; host.append(panel);
        const paint = () => {
          list.replaceChildren();
          for (const attempt of calendarOwnerAttempts(owner)) {
            const row = document.createElement('div'); row.className = 'calendar-recovery-row';
            const label = document.createElement('p'); label.textContent = `${attempt.title} · ${attempt.start} · ${attempt.calendar} · ${attempt.operation}`;
            const retry = document.createElement('button'); retry.type = 'button'; retry.className = 'btn-line btn-sm'; retry.textContent = 'Retry same request';
            const forget = document.createElement('button'); forget.type = 'button'; forget.className = 'btn-line btn-sm'; forget.textContent = 'Forget';
            const explanation = document.createElement('small'); explanation.textContent = 'Forgetting removes only this local reminder; it does not undo or cancel the calendar operation.';
            const error = document.createElement('p'); error.setAttribute('role','alert');
            retry.onclick = async () => {
              if (busy) return; busy++; const check = verification; retry.disabled = forget.disabled = back.disabled = true;
              try { if (await calendarOwner() !== owner) { list.replaceChildren(); note.textContent = 'Owner session changed. Reopen this list.'; return; } await calendarRunAttempt(attempt, () => {}); if (surface.current() && panelActive && check === verification) paint(); }
              catch (e) { if (panelActive && check === verification) { if (!calendarAttempts.has(attempt.id)) paint(); else error.textContent = e.message; } }
              finally { busy--; retry.disabled = forget.disabled = back.disabled = false; }
            };
            forget.onclick = async () => {
              try { if (await calendarOwner() !== owner) { list.replaceChildren(); note.textContent = 'Owner session changed. Reopen this list.'; return; } calendarAttempts.delete(attempt.id); calendarAttemptsChanged(); paint(); }
              catch (e) { error.textContent = e.message; }
            };
            row.append(label,retry,forget,explanation,error); list.append(row);
          }
        };
        const reverify = async () => {
          const check = ++verification; list.replaceChildren(); sessionRetry.hidden = true;
          note.textContent = 'Verifying owner session…';
          try {
            const verified = await calendarOwner();
            if (!panelActive || check !== verification) return;
            owner = verified; note.textContent = 'These changes may already have happened. Retry only the same request, or forget its local reminder.'; paint();
          } catch (error) {
            if (!panelActive || check !== verification) return;
            note.textContent = error.message; sessionRetry.hidden = false;
          }
        };
        sessionRetry.onclick = reverify; window.addEventListener('focus',reverify);
        paint(); back.focus();
      },
      async close() { await session.close(); },
      setBusy(value) { busy += value ? 1 : -1; }
    };
    session.onDispose(() => { disposed = true; prompt?.finish(false); cleanup(); if (origin?.isConnected) origin.focus(); });
    void mount(surface);
  }});
}

function calendarReviewOpen(origin) {
  return calendarSurface('Unconfirmed calendar changes',origin, async surface => {
    await surface.show({title:'Unconfirmed calendar changes',body:'',actions:[]});
    await surface.review(() => surface.close());
  });
}

// The Focus strip opens an event as a Signoff card: the "when" is the grey notice line, the body is the description and
// guests, and the actions are the personal tracking choices. Before the end it asks for a quick "Got it"; after the end,
// whether it happened.
const calendarCheck = '<svg width="12" height="12" viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 7.5l3 3 6-7"/></svg>';
function calendarEventSpan(event) {
  const allDay = event.start.length === 10;
  const start = +(allDay ? calendarDayStart(event.start) : new Date(event.start));
  const endValue = typeof event.end === 'string' && event.end ? event.end : '';
  const end = endValue ? +(endValue.length === 10 ? calendarDayStart(endValue) : new Date(endValue)) : start;
  return {start, end: Number.isFinite(end) ? end : start};
}
const calendarMinutes = ms => { const m = Math.max(1, Math.round(ms / 60000)); return m < 60 ? `${m} min` : `${Math.round(m / 60)} ${Math.round(m / 60) === 1 ? 'hour' : 'hours'}`; };
function calendarCardNotice(event, calendar, now = Date.now()) {
  const {start, end} = calendarEventSpan(event), when = calendarEventWhen(event);
  let lead;
  if (now >= end) lead = `Ended ${calendarMinutes(now - end)} ago`;
  else if (now >= start) lead = 'Happening now';
  else if (start - now <= 3600000) lead = `Starts in ${calendarMinutes(start - now)}`;
  else lead = `Starts at ${event.start.length === 10 ? calendarDateLabel(event.start) : calendarTime(new Date(event.start))}`;
  return [lead, when, calendar?.name || '', now >= end ? 'did it happen?' : ''].filter(Boolean).join(' · ');
}
// The pop-up's grey line: "Starts in 14 min · 11:00 PM – 11:30 PM".
function calendarToastLine(event, now = Date.now()) {
  const lead = calendarCardNotice(event, null, now).split(' · ')[0];
  const time = event.start.length === 10 ? 'All day' : calendarTimeRange(new Date(event.start), new Date(event.end));
  return `${lead} · ${time}`;
}
function calendarCardBody(event, calendar, attendee, now = Date.now()) {
  const ended = now >= calendarEventSpan(event).end;
  const own = new Set((calendar?.organizers || []).map(address => address.toLowerCase()));
  const guests = (event.attendees || []).filter(a => !own.has(String(a.email).toLowerCase()));
  const meet = event.meet_url && /^https:\/\/meet\.google\.com\//.test(event.meet_url) ? `<a href="${esc(event.meet_url)}" target="_blank" rel="noopener noreferrer">Join Google Meet</a>` : '';
  const where = [event.location ? calendarLinkify(event.location) : '', meet].filter(Boolean).join(' · ');
  const body = [
    event.description ? `<div class="calendar-description">${calendarLinkify(event.description)}</div>` : '',
    guests.length ? `<p>With ${guests.map(a => `${esc(calendarDisplayAddress(a.email))} (${esc(calendarGuestLabel(a.status).toLowerCase())})`).join(', ')}</p>` : '',
    where ? `<p>${where}</p>` : ''].filter(Boolean).join('');
  const button = (label, attrs = '', cls = 'sg-reject') => `<button type="button" class="${cls}" ${attrs}>${cls.includes('primary') ? calendarCheck : ''}${esc(label)}</button>`;
  const status = (label, value, primary) => button(label, `data-calendar-status-choice="${value}"`, primary ? 'sg-approve sg-primary-action' : 'sg-reject');
  // The private marks stand apart from what changes the calendar itself.
  const marks = [status('Rescheduled','rescheduled'), ...(ended ? [status("Didn't happen",'cancelled'), status('It happened','completed',true)] : [status('Cancelled','cancelled')])];
  const actions = [
    ...(attendee?.status === 'needsAction' ? [['accepted','Accept'],['tentative','Maybe'],['declined','Decline']].map(([value,label]) => button(label, `data-card-respond="${value}"`)) : []),
    ...(event.series_id && event.series_id !== event.id ? [button('Open series', 'data-card-series')] : []),
    ...(calendar?.writable ? [button('Delete', 'data-card-delete')] : []),
    ...(ended ? [] : [...(calendar?.writable ? [button('Edit event', 'data-card-edit')] : []), button('Got it', 'data-card-ack', 'sg-approve sg-primary-action')])];
  return `<div class="sg-focus sg-body sg-single"><div class="sg"><section class="sg-toread"><div class="sg-rows">
    <article class="sg-row sg-open" data-state="pending" data-input="1" data-kind="acknowledge"><div class="sg-detail"><div class="sg-detail-body">
      <div class="sg-attention-meta"><p class="sg-notice">${esc(calendarCardNotice(event, calendar, now))}</p></div>
      ${body ? `<div class="sg-preview"><div class="sg-report">${body}</div></div>` : ''}
      <p class="sg-notice calendar-status-note" role="status"></p><p class="ferr calendar-detail-error" role="alert"></p>
    </div><div class="sg-detail-footer"><div class="calendar-card-marks" role="group" aria-label="Your note on this event"><p><strong>Your note on this event</strong> Only for you; guests aren’t notified.</p><div class="sg-actions">${marks.join('')}</div></div>
      <div class="sg-feedbackwrap"><textarea class="sg-feedback calendar-comment" rows="1" spellcheck="true" aria-label="Comment (optional)" placeholder="Add a comment…"></textarea></div>
      ${actions.length ? `<div class="sg-actionarea"><div class="sg-actions">${actions.join('')}</div></div>` : ''}</div></div></article></div></section></div></div>`;
}

// The card's comment is filed into Context as a plain upload: the event's title and day name it, and the guests other than
// the owner are listed under the comment so the filer can link them.
function calendarCommentPayload(event, calendar, text) {
  const own = new Set((calendar?.organizers || []).map(address => address.toLowerCase())), seen = new Set(), guests = [];
  for (const a of event.attendees || []) {
    const name = calendarDisplayAddress(a.email).trim(), key = name.toLowerCase();
    if (!name || own.has(key) || seen.has(key)) continue;
    seen.add(key); guests.push(name);
  }
  const day = event.start.length === 10 ? event.start : calendarDateString(new Date(event.start));
  return {text:text.trim() + (guests.length ? `\n\nGuests: ${guests.join(', ')}` : ''), notes:`Meeting notes: ${event.title || 'Event'}, ${day}`};
}

// `opts.card` (from the Focus strip) shows the Signoff card; `opts.onDone` runs after a status is saved or "Got it" is pressed.
async function calendarOpen(event, calendars, refresh, clicked = event, origin = document.activeElement, opts = {}) {
  const statusTarget = calendarStatusTarget(clicked);
  return calendarSurface(event.title || 'Event',origin, async surface => {
    let detailGeneration = 0;
    const detail = async requested => {
      const generation = ++detailGeneration;
      await surface.show({title:'Event',body:'<p role="status">Loading event…</p>',actions:[]});
      try {
        const result = await calendarCall('calendar_event_get', {connection_id:requested.connection_id, calendar_id:requested.calendar_id, event_id:requested.id});
        if (!surface.current() || generation !== detailGeneration) return;
        event = result.event;
        const calendar = calendars.find(c => c.id === event.calendar_id && c.connection_id === event.connection_id);
        const attendee = event.attendees.find(a => calendar?.organizers?.some(address => address.toLowerCase() === a.email.toLowerCase()));
        const recurring = !!event.series_id || event.recurrence.length > 0;
        const responseActions = attendee ? ['accepted','tentative','declined'].map(response => { const key = newRequestId(), attempt = calendarAttempt('calendar_event_respond',{...calendarTarget(event),attendee:attendee.email,response},key,clicked,calendar); return ({
          label:({accepted:'Accept',tentative:'Maybe',declined:'Decline'})[response], onClick:async (close, el) => {
            el.querySelectorAll('.mfoot button').forEach(button => button.disabled = true);
            try { if (await calendarSubmitAttempt(attempt,refresh,surface)) close(); else el.querySelectorAll('.mfoot button').forEach(button => button.disabled = false); }
            catch (error) { $('.calendar-detail-error',el).textContent = error.message; el.querySelectorAll('.mfoot button').forEach(button => button.disabled = false); }
          }}); }) : [];
        if (opts.card) {
          // Files a typed comment before the card closes; false (with the reason shown) keeps the card open to try again.
          let commentRequest = null;
          const fileComment = async el => {
            const field = $('.calendar-comment',el), text = field?.value.trim() || '';
            if (!text) return true;
            const payload = calendarCommentPayload(event,calendar,text), signature = JSON.stringify(payload);
            if (commentRequest?.signature !== signature) commentRequest = {signature, key:newRequestId()};
            try {
              const result = await post('/root/context/upload', {...payload, idempotency_key:commentRequest.key});
              if (!result || result.error) throw new Error(result?.error || '');
            } catch (error) { $('.calendar-detail-error',el).textContent = `Comment not saved. ${error.message || 'Try again.'}`; return false; }
            commentRequest = null; field.value = ''; say('Comment added to the Context queue.', {at:el});
            return true;
          };
          const respond = (response, el) => {
            const key = newRequestId(), attempt = calendarAttempt('calendar_event_respond',{...calendarTarget(event),attendee:attendee.email,response},key,clicked,calendar);
            return (async () => {
              el.querySelectorAll('.sg-actions button').forEach(button => button.disabled = true);
              try { if (await calendarSubmitAttempt(attempt,refresh,surface)) { if (await fileComment(el)) await surface.close(); else el.querySelectorAll('.sg-actions button').forEach(button => button.disabled = false); return; } }
              catch (error) { $('.calendar-detail-error',el).textContent = error.message; }
              el.querySelectorAll('.sg-actions button').forEach(button => button.disabled = false);
            })();
          };
          await surface.show({title:event.title || 'Event', body:calendarCardBody(event,calendar,attendee), actions:[], onBack:() => surface.close(), onOpen:el => {
            const area = el.closest('.agfocus-surface');
            area?.classList.add('agfocus-review-open');
            const comment = $('.calendar-comment',el);
            // Grows with the text, like the other Signoffs' comment fields.
            const fit = () => { comment.style.height = ''; if (comment.offsetParent && comment.scrollHeight > comment.clientHeight) comment.style.height = comment.scrollHeight + comment.offsetHeight - comment.clientHeight + 'px'; };
            comment.addEventListener('input', fit);
            const finish = async () => { if (!await fileComment(el)) return; try { await opts.onDone?.(); } catch (error) { say(error.message, {at:el,error:true}); } await surface.close(); };
            const unsubscribe = calendarStatusEditor(el,statusTarget,surface,clicked,calendar,finish);
            const on = (attr, handler) => el.querySelectorAll(`[${attr}]`).forEach(button => { button.onclick = handler; });
            on('data-card-ack', finish);
            on('data-card-respond', event2 => void respond(event2.currentTarget.dataset.cardRespond, el));
            on('data-card-series', () => void surface.back(() => detail({...event,id:event.series_id})));
            on('data-card-delete', () => void surface.back(() => calendarDelete(event,refresh,surface,() => detail(event),clicked,calendar)));
            on('data-card-edit', () => void surface.back(() => calendarEdit(event,calendars,refresh,null,surface,() => detail(event),clicked)));
            return () => { unsubscribe?.(); area?.classList.remove('agfocus-review-open'); };
          }});
          return;
        }
        await surface.show({title:event.title || 'Event', body:calendarDetailBody(event,calendar,attendee,recurring,statusTarget),
          onOpen:el => calendarStatusEditor(el,statusTarget,surface,clicked,calendar), onBack:() => surface.close(), actions:[
          ...responseActions,
          ...(event.series_id && event.series_id !== event.id ? [{label:'Open series', navigation:true, onClick:() => surface.back(() => detail({...event,id:event.series_id}))}] : []),
          ...(calendar?.writable ? [{label:'Delete', navigation:true, onClick:() => surface.back(() => calendarDelete(event,refresh,surface,() => detail(event),clicked,calendar))},
            {label:'Edit', primary:true, navigation:true, onClick:() => surface.back(() => calendarEdit(event,calendars,refresh,null,surface,() => detail(event),clicked))}] : [])]});
      } catch (error) {
        if (surface.current() && generation === detailGeneration) await surface.show({title:'Event',body:`<p class="calendar-detail-error" role="alert">${esc(error.message)}</p>`,onBack:() => surface.close(),actions:[{label:'Retry',onClick:() => detail(requested)}]});
      }
    };
    await detail(event);
  });
}

// Personal status editor inside the Focus detail; returns its store unsubscribe.
function calendarStatusEditor(el, target, surface, clicked, calendar, onSaved = null) {
  const pills = Array.from(el.querySelectorAll('[data-calendar-status-choice]')), note = $('.calendar-status-note',el);
  let displayed = calendarStatuses.get(target), busy = false, lastPayload, requestId, attempt;
  const status = () => displayed?.status || 'pending', revision = () => displayed?.revision || 0;
  // No draft exists, so the editor always follows the confirmed store value.
  const adopt = () => {
    const {known,denied} = calendarStatuses.state, fresh = calendarStatuses.get(target);
    if (!known || denied || (fresh?.revision || 0) === revision()) return;
    displayed = fresh; note.textContent = '';
  };
  const sync = () => {
    const {known,denied,error} = calendarStatuses.state, usable = known && !denied;
    if (usable && !busy) adopt();
    if (usable && note.textContent.startsWith('Status unknown')) note.textContent = '';
    if (!usable) { for (const pill of pills) { pill.disabled = true; pill.setAttribute('aria-pressed','false'); } note.textContent = denied ? error : `Status unknown. ${error || 'Not loaded yet.'}`; ensureRetry(); return; }
    $('[data-calendar-status-retry]',el)?.remove();
    for (const pill of pills) { pill.disabled = busy; pill.setAttribute('aria-pressed',String(pill.dataset.calendarStatusChoice === status())); }
  };
  const ensureRetry = () => {
    if (calendarStatuses.state.denied || $('[data-calendar-status-retry]',el)) return;
    const retry = document.createElement('button'); retry.type = 'button'; retry.className = 'btn-line btn-sm'; retry.textContent = 'Retry'; retry.dataset.calendarStatusRetry = '';
    retry.onclick = async () => { retry.disabled = true; await calendarStatuses.refresh(); retry.disabled = false; sync(); };
    note.after(retry);
  };
  const choose = async chosen => {
    let saved = false;
    const {known,denied} = calendarStatuses.state;
    if (busy || !known || denied) return;
    // Already that status: nothing to save, but a card that waits on the choice still finishes.
    if (chosen === status()) { if (onSaved) await onSaved(); return; }
    const payload = JSON.stringify([target,chosen,revision()]);
    if (payload !== lastPayload) { requestId = newRequestId(); lastPayload = payload; attempt = calendarAttempt('personal_status',{target,status:chosen,revision:revision()},requestId,clicked,calendar); }
    busy = true; surface.setBusy(true); note.textContent = 'Saving…'; sync();
    try {
      if (!await calendarSubmitAttempt(attempt,null,surface)) { note.textContent = 'Retry cancelled; the outcome remains unconfirmed.'; return; } displayed = calendarStatuses.get(target);
      note.textContent = `Saved: ${calendarStatusLabels[displayed.status]}.`; saved = true;
    } catch (error) {
      if (calendarStatuses.state.denied) note.textContent = calendarStatuses.state.error;
      else if (calendarStatusConflict(error)) {
        await calendarStatuses.refresh();
        displayed = calendarStatuses.get(target);
        note.textContent = calendarStatuses.state.known && !calendarStatuses.state.error ? `Changed elsewhere. Now ${calendarStatusLabels[status()]}; choose again to change it.` : 'Changed elsewhere and the current status couldn’t be loaded. Retry.';
      } else {
        const definite = error.httpStatus >= 400 && error.httpStatus < 500 && ![408,429].includes(error.httpStatus) && error.code !== 'invalid_response';
        note.textContent = definite ? `Not saved: ${error.message} Click the status again to retry.` : `Couldn’t confirm the save. ${error.message || ''} Click the status again to retry.`;
      }
    } finally { busy = false; surface.setBusy(false); sync(); }
    if (saved && onSaved) await onSaved();
  };
  for (const pill of pills) pill.onclick = () => choose(pill.dataset.calendarStatusChoice);
  // Opened from the Focus strip, nothing else has read the statuses yet: read them now instead of waiting for a Retry.
  if (!calendarStatuses.state.known && !calendarStatuses.state.denied) void calendarStatuses.refresh();
  sync();
  return calendarStatuses.subscribe(() => { if (!busy) sync(); });
}

function calendarDelete(event, refresh, surface, back, clicked = event, calendar = null) {
  const key = newRequestId(), attempt = calendarAttempt('calendar_event_delete',calendarTarget(event),key,clicked,calendar);
  return surface.show({title:'Delete event?',onBack:() => surface.close(),body:`<p>${esc(event.title)}${event.recurrence.length ? ' (whole series)' : ''}</p><p>Guests receive the provider’s cancellation notice.</p><p class="calendar-detail-error" role="alert"></p>`,actions:[
    {label:'Cancel',navigation:true,onClick:() => surface.back(back)}, {label:'Delete',primary:true,onClick:async (close,el) => {
      const button = $('.mfoot .primary',el); button.disabled = true;
      try { if (await calendarSubmitAttempt(attempt,refresh,surface)) close(); else button.disabled = false; }
      catch (error) { $('.calendar-detail-error',el).textContent = error.message; button.disabled = false; }
    }}]});
}

// Edits an existing event; new events are made by chatting with Ordubashy.
function calendarEdit(event, calendars, refresh, origin = document.activeElement, surface = null, back = null, clicked = event) {
  if (!surface) return calendarSurface('Edit event',origin, current => calendarEdit(event,calendars,refresh,origin,current,() => current.close()));
  const writable = calendars.filter(c => c.writable);
  const active = calendars.find(c => c.id === event.calendar_id && c.connection_id === event.connection_id);
  // An all-day event is stored with the day after its last one; the form shows and takes the last day.
  const start = event.start, allDay = start.length === 10, end = allDay ? calendarAddDays(event.end,-1) : event.end;
  const repeatOptions = [['','Does not repeat'],['RRULE:FREQ=DAILY','Every day'],['RRULE:FREQ=WEEKLY','Every week'],['RRULE:FREQ=MONTHLY','Every month']];
  const recurrence = event.recurrence.join('\n');
  if (!repeatOptions.some(([value]) => value === recurrence)) repeatOptions.push([recurrence,'Current repeat pattern']);
  const reminder = event.default_reminders ? 'default' : event.reminders.join(',');
  const reminderOptions = [['default','Calendar default'],['','None'],['5','5 minutes before'],['10','10 minutes before'],['30','30 minutes before'],['60','1 hour before'],['1440','1 day before']];
  if (!event.default_reminders) reminderOptions.shift();
  if (!reminderOptions.some(([value]) => value === reminder)) reminderOptions.push([reminder,'Current reminders']);
  const selection = c => calendars.indexOf(c);
  let initial, lastPayload, key, attempt;
  return surface.show({title:'Edit event',onBack:() => surface.close(),body:`<form class="calendar-form">
    <label>Calendar<select class="inp" aria-label="Calendar" name="calendar" disabled>${writable.map(c => `<option value="${selection(c)}" ${c === active ? 'selected' : ''}>${esc(c.name)} (${esc(c.provider)})</option>`).join('')}</select></label>
    <label>Invitation from<select class="inp" aria-label="Invitation from" name="organizer" disabled></select></label>
    <label>Title<input class="inp" name="title" required maxlength="1000" value="${esc(event.title || '')}"></label>
    <label class="calendar-inline"><input type="checkbox" name="allDay" ${allDay ? 'checked' : ''}> All day</label>
    <div class="calendar-form-pair"><label>Start<input class="inp" name="start" required type="${allDay ? 'date' : 'datetime-local'}" value="${calendarLocalInput(start)}"></label>
    <label>End<input class="inp" name="end" required type="${allDay ? 'date' : 'datetime-local'}" value="${calendarLocalInput(end)}"></label></div>
    <label>Location or meeting link<input class="inp" name="location" value="${esc(event.location || '')}"></label>
    <label>Guests<input class="inp" name="attendees" placeholder="Email addresses, separated by commas" value="${esc(event.attendees.map(a => a.email).join(', '))}"></label>
    <div class="calendar-form-pair"><label>Repeat<select class="inp" aria-label="Repeat" name="recurrence">${repeatOptions.map(([value,label]) => `<option value="${esc(value)}" ${value === recurrence ? 'selected' : ''}>${label}</option>`).join('')}</select></label>
    <label>Reminder<select class="inp" aria-label="Reminder" name="reminders">${reminderOptions.map(([value,label]) => `<option value="${esc(value)}" ${value === reminder ? 'selected' : ''}>${label}</option>`).join('')}</select></label></div>
    <label class="calendar-inline" data-meet-option><input type="checkbox" name="meet"> Add Google Meet link</label>
    <label>Description<textarea class="inp" name="description">${esc(event.description || '')}</textarea></label>
    <p class="calendar-detail-error" role="alert"></p><button type="button" class="btn-line btn-sm" data-calendar-review>Review unconfirmed changes</button></form>`, actions:[
    {label:'Cancel',navigation:true,onClick:() => surface.back(back)}, {label:'Save',primary:true,onClick:async (close,el) => {
      const form = $('form',el), f = form.elements;
      if (!form.reportValidity()) return;
      const values = Object.fromEntries(new FormData(form));
      const selected = active;
      const changes = {};
      for (const name of ['title','location','description']) if (values[name] !== initial[name]) changes[name] = values[name];
      if (values.start !== initial.start || values.end !== initial.end || values.allDay !== initial.allDay) {
        try {
          for (const name of ['start','end']) {
            // Retain unchanged instants, including seconds and the second occurrence of a repeated DST minute.
            changes[name] = f.allDay.checked ? (name === 'end' ? calendarAddDays(values.end,1) : values.start) : values[name] === initial[name] && values.allDay === initial.allDay ? event[name] : calendarInputInstant(values[name]);
          }
          if (new Date(changes.end) <= new Date(changes.start)) throw new Error('Event end must follow start.');
        } catch (error) { $('.calendar-detail-error',el).textContent = error.message; return; }
        if (!f.allDay.checked) changes.timezone = event.timezone || calendarZone();
      }
      if (values.attendees !== initial.attendees) changes.attendees = values.attendees.split(',').map(s => s.trim()).filter(Boolean);
      if (values.recurrence !== initial.recurrence) changes.recurrence = values.recurrence ? values.recurrence.split('\n') : [];
      if (changes.recurrence?.length && !f.allDay.checked && !changes.timezone) changes.timezone = event.timezone || calendarZone();
      if (values.reminders !== initial.reminders && values.reminders !== 'default') changes.reminders = values.reminders ? values.reminders.split(',').map(Number) : [];
      if (f.meet.checked && selected.provider === 'google') changes.google_meet = true;
      if (!Object.keys(changes).length) { surface.setDirty(() => false); close(); return; }
      const args = {...calendarTarget(event),changes};
      const payload = JSON.stringify(args);
      let owner;
      try { owner = await calendarOwner(); } catch (error) { $('.calendar-detail-error',el).textContent = error.message; return; }
      if (payload !== lastPayload) { key = newRequestId(); lastPayload = payload; attempt = calendarAttempt('calendar_event_update',args,key,clicked,selected); attempt.owner = owner; }
      const button = $('.mfoot .primary',el); button.disabled = true;
      try { if (await calendarSubmitAttempt(attempt,refresh,surface)) { surface.setDirty(() => false); close(); } else button.disabled = false; }
      catch (error) { $('.calendar-detail-error',el).textContent = error.message; button.disabled = false; }
    }}],onOpen:el => {
      const form = $('form',el), f = form.elements;
      $('[data-calendar-review]',el).onclick = () => surface.review();
      const update = () => {
        const selected = active;
        f.organizer.innerHTML = [event.organizer].map(address => `<option>${esc(address)}</option>`).join('');
        $('[data-meet-option]',el).hidden = selected.provider !== 'google' || !!event.meet_url;
        f.meet.checked = false;
      };
      update(); f.calendar.onchange = update;
      // The times held while All day is on: switching it off again gives them back, unless the days were changed.
      let timed = null;
      f.allDay.onchange = () => {
        const on = f.allDay.checked, from = f.start.value, to = f.end.value;
        f.start.type = f.end.type = on ? 'date' : 'datetime-local';
        if (on) {
          timed = {start:from,end:to,first:from.slice(0,10),last:calendarLastDay(from,to)};
          f.start.value = timed.first; f.end.value = timed.last;
        } else {
          const same = timed?.first === from && timed?.last === to;
          f.start.value = same ? timed.start : from+'T10:00'; f.end.value = same ? timed.end : to+'T11:00';
        }
      };
      initial = Object.fromEntries(new FormData(form));
      surface.setDirty(() => JSON.stringify(Object.fromEntries(new FormData(form))) !== JSON.stringify(initial));
      form.onsubmit = e => { e.preventDefault(); $('.mfoot .primary',el).click(); };
    }});
}
