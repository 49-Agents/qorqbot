const CALENDAR_GUIDE_URL = 'https://github.com/49-Agents/qorqbot/blob/main/qorqut-code/extensions/google/docs/CALENDAR.md';
const calendarZone = () => SJ_ZONE;
// Days are literal YYYY-MM-DD strings; only timed events are converted to the app zone, so all-day events never shift.
const calendarDateString = date => typeof date === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(date) ? date : sjDate(date);
const calendarAddDays = (date, days) => sjAddDays(calendarDateString(date), days);
const calendarDateFormat = (date, options, locale = 'en-GB') =>
  new Date(calendarDateString(date) + 'T12:00:00Z').toLocaleDateString(locale, {...options, timeZone: 'UTC'});
const calendarMonthShift = (month, offset) =>
  new Date(Date.UTC(Number(month.slice(0, 4)), Number(month.slice(5, 7)) - 1 + offset, 1)).toISOString().slice(0, 10);
function calendarDayStart(date) {
  const key = calendarDateString(date);
  // Some zones skip midnight, or a whole day: take the first minute that exists.
  for (let minute = 0; minute < 1440; minute++) {
    const start = sjInstant(key, Math.floor(minute / 60), minute % 60);
    if (Number.isFinite(+start)) return start;
  }
  return calendarDayStart(calendarAddDays(key, 1));
}
const calendarLocalInput = value => {
  if (!value || value.length === 10) return value || '';
  const parts = sjParts(value);
  return parts ? `${parts.date}T${parts.time}` : '';
};
function calendarInputInstant(value) {
  const match = /^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})$/.exec(value);
  const instant = match ? sjInstant(match[1], Number(match[2]), Number(match[3])) : new Date(NaN);
  if (!Number.isFinite(+instant)) throw new Error(`Choose a valid time in ${calendarZone()}; this time may fall in a daylight-saving gap.`);
  return instant.toISOString();
}
const calendarTarget = event => ({connection_id: event.connection_id, calendar_id: event.calendar_id, event_id: event.id, revision: event.revision});
async function calendarCall(operation, args, key) {
  try { return coreData(await post(`/root/operations/${operation}`, {...args, ...(key ? {idempotency_key: key} : {})})); }
  catch (error) {
    if (accessLost(error)) {
      calendarDirectory = null;
      calendarConnection.forget();
    }
    throw error;
  }
}
let calendarDirectory = null, calendarDirectoryFlight = null;
function calendarDirectoryLoad(force = false) {
  if (calendarDirectoryFlight) return calendarDirectoryFlight;
  if (!force && calendarDirectory && Date.now() - calendarDirectory.at < 300000) return Promise.resolve(calendarDirectory.data);
  const flight = calendarDirectoryFlight = calendarCall('calendar_calendars_list').then(data => {
    calendarDirectory = data.errors.length ? null : {data, at: Date.now()};
    calendarConnection.learn(data);
    return data;
  }, error => {
    calendarDirectory = null;
    throw error;
  });
  const clear = () => { calendarDirectoryFlight = null; };
  flight.then(clear, clear);
  return flight;
}
// state: 'unknown' until a list answers (or after lost access), then 'connected' or 'none'; a failed list keeps it.
const calendarConnection = (() => {
  let state = 'unknown', first = null;
  const listeners = new Set();
  const set = next => {
    if (next === state) return;
    state = next;
    calendarAttemptsChanged(listeners, state);
  };
  return {
    get state() { return state; },
    connected: () => state === 'connected',
    learn: data => set(data?.configured === true ? 'connected' : 'none'),
    forget: () => set('unknown'),
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    check() {
      if (state !== 'unknown') return Promise.resolve(state);
      first ||= calendarDirectoryLoad().catch(() => {});
      return first.then(() => state);
    },
  };
})();
const calendarTime = (date, timeZone = calendarZone()) => date.toLocaleTimeString([], {hour: 'numeric', minute: '2-digit', timeZone});
const calendarDateLabel = (date, now = new Date()) => {
  const key = calendarDateString(date);
  for (const [offset, label] of [[0, 'Today'], [1, 'Tomorrow'], [-1, 'Yesterday']]) {
    if (key === calendarDateString(calendarAddDays(now, offset))) return label;
  }
  return calendarDateFormat(key, {day: 'numeric', month: 'short'});
};
// An all-day end is the day after the last one.
const calendarEventWhen = event => {
  if (event.start.length === 10) {
    const last = calendarAddDays(event.end, -1);
    return `${calendarDateLabel(event.start)}${event.start === calendarDateString(last) ? '' : ' – ' + calendarDateLabel(last)} · All day`;
  }
  const start = new Date(event.start), end = new Date(event.end);
  return `${calendarDateLabel(start)} · ${calendarTime(start)} – ${calendarDateString(start) === calendarDateString(end) ? '' : calendarDateLabel(end) + ' · '}${calendarTime(end)}`;
};
const calendarTimeRange = (start, end) => {
  const a = calendarTime(start), b = calendarTime(end), period = value => /\s?([AP]M)$/i.exec(value)?.[1];
  if (!period(a) || !period(b)) return `${a} – ${b}`;
  const trim = value => value.replace(/:00(?=\s?[AP]M$)/i, '');
  return `${period(a) === period(b) ? trim(a).replace(/\s?[AP]M$/i, '') : trim(a)} – ${trim(b)}`;
};
const calendarTone = index => index < 0 ? 'none' : String(index % 6);
const calendarChevron = path => `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${path}"/></svg>`;
const CALENDAR_BACK = calendarChevron('m15 18-6-6 6-6'), CALENDAR_ON = calendarChevron('m9 18 6-6-6-6');
const CALENDAR_MONTH_HTML = `<div class="calendar-month-heading"><h2></h2><div><button type="button" class="calendar-icon" data-month-prev aria-label="Previous month">${CALENDAR_BACK}</button><button type="button" class="calendar-icon" data-month-next aria-label="Next month">${CALENDAR_ON}</button></div></div>
  <div class="calendar-month" role="group" aria-label="Choose a date"></div>`;

const calendarStatusLabels = {pending: 'Pending', completed: 'Completed', cancelled: 'Cancelled', rescheduled: 'Rescheduled'};
const calendarStatusMarks = {
  completed: '<path d="M5 12.5l4.5 4.5L19 7.5"/>', cancelled: '<path d="M6 6l12 12M18 6L6 18"/>',
  rescheduled: '<path d="M20 12a8 8 0 1 1-2.5-5.8"/><path d="M20 4v4.5h-4.5"/>'};
const calendarStatusMark = status => calendarStatusMarks[status] ? `<i class="calendar-status-mark" aria-hidden="true"><svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round">${calendarStatusMarks[status]}</svg></i>` : '';

const calendarDisplayAddress = value => String(value ?? '').replace(/^mailto:/i, '');
const calendarGuestLabel = status => ({needsAction: 'Awaiting response', accepted: 'Accepted', tentative: 'Maybe', declined: 'Declined'})[status] || String(status ?? '');
calendarGuestLabel.replies = [['accepted', 'Accept'], ['tentative', 'Maybe'], ['declined', 'Decline']];
function calendarLinkify(text) {
  const source = String(text ?? '');
  let out = '', last = 0;
  for (const match of source.matchAll(/https?:\/\/[^\s<>"']+/gi)) {
    const label = match[0].replace(/[.,;:!?)\]]+$/, ''), trailing = match[0].slice(label.length);
    let href = null;
    try {
      const url = new URL(label);
      if (url.protocol === 'http:' || url.protocol === 'https:') href = url.href;
    } catch (_) {}
    out += esc(source.slice(last, match.index)) + (href
      ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>${esc(trailing)}` : esc(match[0]));
    last = match.index + match[0].length;
  }
  return out + esc(source.slice(last));
}
calendarLinkify.place = (event, separator) => [event.location ? calendarLinkify(event.location) : '',
  event.meet_url && /^https:\/\/meet\.google\.com\//.test(event.meet_url) ? `<a href="${esc(event.meet_url)}" target="_blank" rel="noopener noreferrer">Join Google Meet</a>` : '',
].filter(Boolean).join(separator);
function calendarWhenParts(event) {
  const day = date => calendarDateFormat(date, {weekday: 'short', day: 'numeric', month: 'short', year: 'numeric'}, []);
  const days = (from, to, same) => same ? day(from) : `${day(from)} – ${day(to)}`;
  if (event.start.length === 10) {
    const last = calendarAddDays(event.end, -1);
    return {date: days(event.start, last, event.start === calendarDateString(last)), time: 'All day'};
  }
  const start = new Date(event.start), end = new Date(event.end);
  if (isNaN(start) || isNaN(end)) return {time: calendarEventWhen(event)};
  const zone = new Intl.DateTimeFormat([], {timeZone: calendarZone(), timeZoneName: 'short'})
    .formatToParts(start).find(part => part.type === 'timeZoneName')?.value || '';
  return {date: days(start, end, calendarDateString(start) === calendarDateString(end)),
    time: `${calendarTime(start)} – ${calendarTime(end)}${zone ? ' ' + zone : ''}`};
}
function calendarDetailBody(event, calendar, attendee, recurring, statusTarget) {
  const row = (label, value) => value ? `<div class="calendar-meta-row"><dt>${label}</dt><dd>${value}</dd></div>` : '';
  const when = calendarWhenParts(event), guests = event.attendees || [];
  const recurrence = recurring ? `<p class="muted calendar-recurrence">${event.recurrence_edit_scope === 'series' || event.recurrence.length ? 'Recurring series. Changes here apply to the series.' : 'Occurrence of a recurring event.'}</p>` : '';
  return `<div class="calendar-detail">
    <dl class="calendar-meta">
      ${row('When', `${when.date ? `<span class="calendar-when-date">${esc(when.date)}</span>` : ''}<strong class="calendar-when-time">${esc(when.time)}</strong>`)}
      ${row('Where', calendarLinkify.place(event, '<br>'))}
      ${row('Calendar', esc(calendar?.name || ''))}
      ${row('Organizer', esc(calendarDisplayAddress(event.organizer)))}
      ${row('Invitation', attendee ? esc(calendarGuestLabel(attendee.status)) : '')}
    </dl>
    ${recurrence}
    ${event.description ? `<section class="calendar-about"><h3>About</h3><div class="calendar-description">${calendarLinkify(event.description)}</div></section>` : ''}
    ${guests.length ? `<details class="calendar-guests"><summary>Guests (${guests.length})</summary><ul>${guests.map(a => `<li><span>${esc(calendarDisplayAddress(a.email))}</span><small>${esc(calendarGuestLabel(a.status))}</small></li>`).join('')}</ul></details>` : ''}
    <div class="calendar-personal-status"><span class="calendar-status-label" aria-hidden="true">Your tracking status</span>
      <div class="calendar-status-pills" role="group" aria-label="Your tracking status">${Object.entries(calendarStatusLabels).map(([value, label]) => `<button type="button" class="calendar-status-pill" data-calendar-status-choice="${value}" aria-pressed="false">${label}</button>`).join('')}</div>
      <p class="muted calendar-status-help">Only for you; guests aren’t notified.${statusTarget.occurrence_start ? ` Applies to the ${esc(calendarDateLabel(statusTarget.occurrence_start))} occurrence only.` : ''}</p>
      <p class="calendar-status-note" role="status"></p></div>
    <p class="calendar-detail-error" role="alert"></p></div>`;
}
// A nonrecurring event has an empty occurrence, so moving it keeps its mark.
function calendarStatusTarget(event) {
  const recurring = event.series_id || event.recurrence?.length > 0;
  const occurrence_start = !recurring || !event.start ? '' : event.start.length === 10 ? event.start : new Date(event.start).toISOString();
  return {connection_id: event.connection_id, calendar_id: event.calendar_id, event_id: event.id, occurrence_start};
}
const calendarStatusKey = t => JSON.stringify([t.connection_id, t.calendar_id, t.event_id, t.occurrence_start]);

const calendarStatuses = (() => {
  const items = new Map(), savedAt = new Map(), listeners = new Set();
  let known = false, denied = false, error = '', epoch = 0, generation = 0, inflight = null;
  const notify = () => calendarAttemptsChanged(listeners);
  const settle = () => {
    known = true;
    denied = false;
    error = '';
  };
  const lost = () => {
    items.clear();
    savedAt.clear();
    known = false;
    generation++;
    inflight = null;
    clearEtagCache();
    denied = true;
    error = 'Personal statuses are unavailable; sign in again.';
  };
  const valid = item => item && ['connection_id', 'calendar_id', 'event_id', 'occurrence_start'].every(name => typeof item[name] === 'string')
    && calendarStatusLabels[item.status] && Number.isInteger(item.revision) && item.revision > 0;
  const invalid = () => Object.assign(new Error('The server returned an invalid response.'), {code: 'invalid_response'});
  return {
    get state() { return {known, denied, error}; },
    get: target => items.get(calendarStatusKey(target)) || null,
    // null is unknown (never loaded), not pending.
    statusOf(event) { return known ? items.get(calendarStatusKey(calendarStatusTarget(event)))?.status || 'pending' : null; },
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    refresh() {
      if (inflight) return inflight;
      const gen = generation, started = ++epoch;
      const run = (async () => {
        try {
          const data = coreData(await api('/root/calendar-statuses'));
          if (gen !== generation) return;
          if (!Array.isArray(data.items) || !data.items.every(valid)) throw invalid();
          const next = new Map(data.items.map(item => [calendarStatusKey(item), item]));
          // A save finished after this read began is newer than the read.
          for (const [key, local] of items) {
            if ((savedAt.get(key) || 0) > started && local.revision > (next.get(key)?.revision || 0)) next.set(key, local);
          }
          items.clear();
          next.forEach((item, key) => items.set(key, item));
          settle();
        } catch (e) {
          if (gen !== generation) return;
          if (accessLost(e)) lost();
          else error = known ? `Couldn’t refresh statuses; showing the last known ones. ${e.message}` : `Personal statuses unavailable. ${e.message}`;
        } finally { if (inflight === run) inflight = null; }
        notify();
      })();
      return inflight = run;
    },
    async save(target, status, expectedRevision, requestId) {
      const gen = generation;
      let item;
      try {
        item = coreData(await post('/root/calendar-statuses', {...target, status, expected_revision: expectedRevision, request_id: requestId})).item;
      } catch (e) {
        if (accessLost(e)) {
          lost();
          notify();
        }
        throw e;
      }
      if (!valid(item) || calendarStatusKey(item) !== calendarStatusKey(target) || item.status !== status) throw invalid();
      if (gen === generation) {
        const key = calendarStatusKey(item);
        if (item.revision >= (items.get(key)?.revision || 0)) items.set(key, item);
        savedAt.set(key, ++epoch);
        settle();
        notify();
      }
      return item;
    }};
})();

// Minutes of the app-zone day that the event covers on `day`.
function calendarDaySpan(event, day) {
  if (!event.start || event.start.length === 10 || event.status === 'cancelled') return null;
  const start = sjParts(event.start), end = sjParts(event.end), key = calendarDateString(day);
  if (!start || !end || end.date < key || start.date > key || new Date(event.end) <= new Date(event.start)) return null;
  const from = start.date < key ? 0 : start.hour * 60 + Number(start.time.slice(3));
  const to = end.date > key ? 1440 : end.hour * 60 + Number(end.time.slice(3));
  if (to === 0 && +new Date(event.end) === +calendarDayStart(key)) return null;
  return {event, start: from, end: Math.max(from + 1, to)};
}
function calendarEventLanes(spans) {
  const result = [];
  let group = [], ends = [], groupEnd = -1;
  const finish = () => {
    for (const item of group) result.push({...item, columns: ends.length});
    group = [];
    ends = [];
  };
  for (const span of [...spans].sort((a, b) => a.start - b.start || b.end - a.end)) {
    if (span.start >= groupEnd) finish();
    let lane = ends.findIndex(end => end <= span.start);
    if (lane < 0) lane = ends.length;
    ends[lane] = span.end;
    group.push({...span, lane});
    groupEnd = Math.max(groupEnd, span.end);
  }
  finish();
  return result;
}

// Writes with an unconfirmed outcome, kept for this page session and shown only to the owner who made them.
const calendarAttempts = new Map(), calendarAttemptListeners = new Set();
// Also the notify loop of the other listener sets.
function calendarAttemptsChanged(listeners = calendarAttemptListeners, ...args) {
  for (const listener of [...listeners]) {
    try { listener(...args); } catch (error) { console.error(error); }
  }
}
async function calendarOwner() {
  const session = await loadSession(true);
  if (session?.is_owner !== true || session.principal_kind !== 'human' || typeof session.principal_id !== 'string' || !session.principal_id.trim()) {
    throw new Error('Verify your owner session and try again.');
  }
  return session.principal_id;
}
const calendarDefiniteFailure = error => error?.httpStatus >= 400 && error.httpStatus < 500 && ![408, 429].includes(error.httpStatus) && error.code !== 'invalid_response';
const calendarOwnerAttempts = owner => [...calendarAttempts.values()].filter(attempt => attempt.owner === owner);
async function calendarRunAttempt(attempt, refresh) {
  const owner = await calendarOwner();
  if (attempt.owner && attempt.owner !== owner) throw new Error('This request belongs to a different owner session.');
  attempt.owner = owner;
  const {operation, args, key, id} = attempt, personal = operation === 'personal_status';
  try {
    if (personal) await calendarStatuses.save(args.target, args.status, args.revision, key);
    else await calendarCall(operation, args, key);
  } catch (error) {
    const definite = calendarDefiniteFailure(error);
    if (definite) calendarAttempts.delete(id);
    else calendarAttempts.set(id, attempt);
    calendarAttemptsChanged();
    if (!definite) error.message = `The outcome is unconfirmed. Review unconfirmed calendar changes to retry the same request. ${error.message || ''}`;
    throw error;
  }
  calendarAttempts.delete(id);
  calendarAttemptsChanged();
  if (!personal) try { calendarChanged(refresh); } catch (error) { console.error(error); }
}
const calendarAttempt = (operation, args, key, event, calendar) => ({id: newRequestId(), operation, args, key,
  title: event?.title || args.title || 'Untitled event', start: event?.start || args.start || '', calendar: calendar?.name || args.calendar_id || '',
  occurrence: event ? calendarStatusTarget(event).occurrence_start : ''});
// false: the owner chose not to send.
async function calendarSubmitAttempt(attempt, refresh, surface) {
  const owner = await calendarOwner();
  if (attempt.owner && attempt.owner !== owner) throw new Error('Owner session changed. Try again.');
  attempt.owner = owner;
  const previous = calendarOwnerAttempts(owner).find(old => old.operation === attempt.operation
    && old.occurrence === attempt.occurrence && JSON.stringify(old.args) === JSON.stringify(attempt.args));
  const choice = previous && await surface.chooseAttempt();
  if (choice === 'cancel') return false;
  await calendarRunAttempt(choice === 'retry' ? previous : attempt, refresh);
  return true;
}

const calendarChanges = new Set();
function calendarChanged(refresh) {
  calendarAttemptsChanged(calendarChanges);
  refresh?.();
}

function calendarMount(host, {isCurrent = () => true} = {}) {
  const monthStart = day => calendarDateString(day).slice(0, 7) + '-01';
  // Monday = 0.
  const weekday = day => (new Date(day + 'T12:00:00Z').getUTCDay() + 6) % 7;
  let date = calendarDateString(new Date()), month = monthStart(date), viewDays = 1, generation = 0, active = true;
  let repaint = () => {}, dispose = () => {}, scrollKey = '', scrollTop = 0;
  const render = async () => {
    const oldGrid = $('.calendar-week', host);
    if (oldGrid) scrollTop = oldGrid.scrollTop;
    dispose();
    const mine = ++generation;
    const countForWidth = () => host.clientWidth <= 600 ? 1 : viewDays;
    const count = countForWidth(), zone = calendarZone();
    const first = count === 7 ? calendarAddDays(date, -weekday(date)) : date;
    const last = calendarAddDays(first, count), dates = Array.from({length: count}, (_, i) => calendarAddDays(first, i));
    host.innerHTML = `<section class="pane calendar-page" aria-label="Calendar" style="--calendar-columns:${count}">
      <header class="calendar-toolbar"><div class="calendar-title"><button type="button" class="calendar-icon calendar-rail-toggle" data-calendar-rail-toggle><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/></svg></button><h1 class="calendar-range"><button type="button" data-calendar-title aria-haspopup="dialog" aria-expanded="false" title="Choose a date"><span></span>${calendarChevron('m6 9 6 6 6-6')}</button></h1><time class="calendar-clock" aria-label="Current time"></time></div>
        <div class="calendar-controls">
          <div class="calendar-nav"><button type="button" class="calendar-icon" data-calendar-prev aria-label="Previous days">${CALENDAR_BACK}</button><button type="button" class="calendar-icon" data-calendar-next aria-label="Next days">${CALENDAR_ON}</button></div>
          <div class="seg calendar-view" role="group" aria-label="Calendar view">${[[1, 'Day'], [7, 'Week']].map(([days, label]) => `<button type="button" data-calendar-view="${days}" aria-pressed="${days === viewDays}">${label}</button>`).join('')}</div>
          <button type="button" class="btn-line btn-sm" data-calendar-unconfirmed hidden>Unconfirmed changes</button>
        </div></header>
      <div class="calendar-layout"><aside class="calendar-sidebar" aria-label="Calendar navigation">
        ${CALENDAR_MONTH_HTML}<div class="calendar-sources"><h2>Calendars</h2><div></div></div>
      </aside><div class="calendar-rail-split" role="separator" aria-orientation="vertical" aria-label="Resize the calendar sidebar" tabindex="0" title="Drag to resize; double-click to reset"></div><main class="calendar-main">
        <div class="calendar-status" role="status">Loading calendars…</div><div class="calendar-dayheads"></div><div class="calendar-all-day" hidden></div><div class="calendar-week" aria-label="Hourly calendar grid"></div><div class="calendar-more"></div>
      </main></div></section>`;
    const page = $('.calendar-page', host);
    const sizePage = () => page.classList.toggle('calendar-compact', host.clientWidth <= 600);
    sizePage();
    calendarRailSplit(page);
    const railToggle = $('[data-calendar-rail-toggle]', page);
    const paintRail = () => {
      const hidden = calendarRailHidden.get(), label = hidden ? 'Show the month and calendars' : 'Hide the month and calendars';
      page.classList.toggle('calendar-rail-hidden', hidden);
      railToggle.setAttribute('aria-expanded', String(!hidden));
      railToggle.setAttribute('aria-label', label);
      railToggle.title = label;
    };
    railToggle.onclick = () => {
      calendarRailHidden.set(!calendarRailHidden.get());
      paintRail();
    };
    paintRail();
    const current = () => active && page.isConnected && mine === generation && isCurrent();
    const reviewButton = $('[data-calendar-unconfirmed]', page);
    let checks = 0;
    const updateUnconfirmed = async () => {
      const check = ++checks, latest = () => current() && check === checks;
      try {
        const owner = await calendarOwner();
        if (latest()) reviewButton.hidden = !calendarOwnerAttempts(owner).length;
      } catch (_) {
        if (latest()) reviewButton.hidden = true;
      }
    };
    reviewButton.onclick = () => calendarReviewOpen(reviewButton);
    calendarAttemptListeners.add(updateUnconfirmed);
    void updateUnconfirmed();
    const reload = () => { if (current()) return render(); };
    const chooseDate = day => {
      date = day;
      month = monthStart(day);
      reload();
    };
    const monthArrows = (box, step) => {
      $('[data-month-prev]', box).onclick = () => step(-1);
      $('[data-month-next]', box).onclick = () => step(1);
    };
    const paintMonth = (box, shown, choose) => {
      const today = calendarDateString(new Date()), grid = $('.calendar-month', box);
      $('.calendar-month-heading h2', box).textContent = calendarDateFormat(shown, {month: 'long', ...(shown.slice(0, 4) === today.slice(0, 4) ? {} : {year: 'numeric'})});
      const offset = weekday(shown), total = Number(calendarAddDays(calendarMonthShift(shown, 1), -1).slice(8));
      const inRange = day => day >= first && day < last;
      grid.innerHTML = [...'MTWTFSS'].map(day => `<span class="calendar-weekday">${day}</span>`).join('') + (offset ? `<span style="grid-column:span ${offset}"></span>` : '') +
        Array.from({length: total}, (_, i) => {
          const day = calendarAddDays(shown, i), column = (offset + i) % 7, picked = inRange(day);
          const kind = [day === today && 'is-today', picked && 'in-range',
            picked && (i === 0 || column === 0 || !inRange(calendarAddDays(day, -1))) && 'range-start',
            picked && (i === total - 1 || column === 6 || !inRange(calendarAddDays(day, 1))) && 'range-end'].filter(Boolean).join(' ');
          return `<button type="button" class="calendar-monthday${kind ? ' ' + kind : ''}" data-calendar-date="${day}" aria-label="${esc(calendarDateLabel(day))}" aria-pressed="${picked}">${i + 1}</button>`;
        }).join('');
      grid.querySelectorAll('button').forEach(button => button.onclick = () => choose(button.dataset.calendarDate));
    };
    const title = $('[data-calendar-title]', page);
    let monthPop = null;
    const openMonth = () => {
      const box = document.createElement('div');
      box.className = 'calendar-month-pop';
      box.setAttribute('role', 'dialog');
      box.setAttribute('aria-label', 'Choose a date');
      box.innerHTML = `${CALENDAR_MONTH_HTML}<button type="button" class="calendar-month-today" data-month-today><strong>Today</strong><span></span></button>`;
      let shown = monthStart(date);
      const go = day => {
        monthPop.close();
        chooseDate(day);
        $('[data-calendar-title]', host)?.focus({preventScroll: true});
      };
      const paint = () => {
        paintMonth(box, shown, go);
        $('.calendar-month-today span', box).textContent = calendarDateFormat(new Date(), {weekday: 'short', day: 'numeric', month: 'long'});
      };
      const outside = event => { if (!box.contains(event.target) && !title.contains(event.target)) monthPop.close(); };
      const watch = method => { for (const type of ['pointerdown', 'focusin']) document[method](type, outside, true); };
      const close = () => {
        monthPop = null;
        box.remove();
        title.setAttribute('aria-expanded', 'false');
        watch('removeEventListener');
      };
      monthArrows(box, offset => {
        shown = calendarMonthShift(shown, offset);
        paint();
      });
      $('[data-month-today]', box).onclick = () => go(calendarDateString(new Date()));
      box.onkeydown = event => {
        if (event.key !== 'Escape') return;
        event.stopPropagation();
        close();
        title.focus();
      };
      monthPop = {paint, close};
      paint();
      title.setAttribute('aria-expanded', 'true');
      $('.calendar-title', page).append(box);
      watch('addEventListener');
      $('.calendar-monthday.in-range', box)?.focus({preventScroll: true});
    };
    title.onclick = () => monthPop ? monthPop.close() : openMonth();
    const paintDates = () => {
      const today = calendarDateString(new Date()), end = calendarAddDays(last, -1);
      const year = first.slice(0, 4) !== today.slice(0, 4) || end.slice(0, 4) !== today.slice(0, 4) ? {year: 'numeric'} : {};
      const long = {day: 'numeric', month: 'long', ...year};
      $('.calendar-range span', page).textContent = first === end ? calendarDateFormat(first, {weekday: 'long', ...long})
        : first.slice(0, 7) === end.slice(0, 7) ? `${Number(first.slice(8))} – ${calendarDateFormat(end, long)}`
        : `${calendarDateFormat(first, {day: 'numeric', month: 'short'})} – ${calendarDateFormat(end, {day: 'numeric', month: 'short', ...year})}`;
      $('.calendar-dayheads', page).innerHTML = '<span></span>' + dates.map(day => `<div class="calendar-dayhead${day === today ? ' is-today' : ''}"><span class="calendar-dayhead-name">${esc(calendarDateFormat(day, {weekday: 'short'}))}</span><span class="calendar-dayhead-num">${Number(day.slice(8))}</span></div>`).join('');
      paintMonth($('.calendar-sidebar', page), month, day => {
        viewDays = 1;
        chooseDate(day);
      });
      monthPop?.paint();
    };
    page.querySelectorAll('[data-calendar-view]').forEach(button => button.onclick = () => {
      viewDays = Number(button.dataset.calendarView);
      if (viewDays === 7) calendarRailHidden.set(true);
      reload();
    });
    $('[data-calendar-prev]', page).onclick = () => chooseDate(calendarAddDays(first, -count));
    $('[data-calendar-next]', page).onclick = () => chooseDate(last);
    monthArrows($('.calendar-sidebar', page), offset => {
      month = calendarMonthShift(month, offset);
      paintDates();
    });
    paintDates();

    const status = $('.calendar-status', page), events = new Map(), failures = new Map();
    let calendars = [], loading = true, message = '', unconnected = false, failed = false;
    let painted = false, paintedHour = 0, clockDay = calendarDateString(new Date()), clockTimer, observer;
    const hourHeight = () => parseFloat(page.style.getPropertyValue('--calendar-hour')) || 64;
    // px: 24 hours share the grid's height (less 20 of padding), but never below 16 a row.
    const fitHour = () => {
      const grid = $('.calendar-week', page);
      return grid ? Math.max(16, Math.floor((grid.clientHeight - 20) / 24)) : 64;
    };
    const placeNow = () => {
      if (!painted) return;
      const now = sjParts(new Date());
      page.querySelectorAll('.calendar-now').forEach(line => { if (line.parentElement?.dataset.calendarDay !== now?.date) line.remove(); });
      const column = now && page.querySelector(`.calendar-day[data-calendar-day="${now.date}"]`);
      if (!column) return;
      let line = column.querySelector('.calendar-now');
      if (!line) {
        line = document.createElement('div');
        line.className = 'calendar-now';
        line.setAttribute('aria-hidden', 'true');
        column.append(line);
      }
      line.style.top = `${(now.hour * 60 + Number(now.time.slice(3))) / 60 * hourHeight()}px`;
    };
    const syncScrollbar = () => {
      const grid = $('.calendar-week', page);
      page.style.setProperty('--calendar-scrollbar', (grid.offsetWidth - grid.clientWidth) + 'px');
    };
    const eventButton = (event, allDay = false) => {
      const index = calendars.findIndex(c => c.id === event.calendar_id && c.connection_id === event.connection_id), calendar = calendars[index];
      const pending = event.attendees?.some(a => a.status === 'needsAction' && calendar?.organizers?.some(email => email.toLowerCase() === a.email.toLowerCase()));
      const personal = calendarStatuses.statusOf(event), shown = personal && personal !== 'pending' ? personal : '';
      const name = event.title || 'Untitled event';
      const when = allDay ? 'All day' : `${calendarTime(new Date(event.start))} – ${calendarTime(new Date(event.end))}`;
      const label = `${name} · ${when} · ${calendar?.name || ''}${pending ? ' · Invitation' : ''}${shown ? ` · ${calendarStatusLabels[shown]}` : ''}`;
      const button = document.createElement('button');
      button.type = 'button';
      button.className = `calendar-event${allDay ? ' calendar-all-day-event' : ''}${shown ? ` calendar-status-${shown}` : ''}`;
      button.setAttribute('aria-label', label);
      button.title = label;
      button.dataset.calendarTone = calendarTone(index);
      button.innerHTML = `${calendarStatusMark(shown)}<strong>${esc(name)}</strong>`;
      button.onclick = () => calendarOpen(event, calendars, reload, event, button);
      return button;
    };
    const paintGrid = height => {
      page.style.setProperty('--calendar-hour', height + 'px');
      page.classList.toggle('calendar-tight-hours', height < 40);
      page.style.setProperty('--calendar-hours', 24);
      const grid = $('.calendar-week', page);
      grid.innerHTML = `<div class="calendar-axis">${Array.from({length: 24}, (_, i) => height < 22 && i % 2 ? '' : `<span class="calendar-tick" style="top:${i * height}px">${esc(calendarTime(new Date(Date.UTC(2000, 0, 1, i)), 'UTC').replace(/:00(?=\s?[AP]M$)/i, ''))}</span>`).join('')}</div>`;
      const allDayRow = $('.calendar-all-day', page), all = [...events.values()];
      allDayRow.innerHTML = '<span class="calendar-all-day-label">All day</span>';
      allDayRow.hidden = true;
      for (const day of dates) {
        const column = document.createElement('section');
        column.className = 'calendar-day';
        column.dataset.calendarDay = day;
        column.setAttribute('aria-label', calendarDateFormat(day, {weekday: 'long', day: 'numeric', month: 'long'}));
        for (const span of calendarEventLanes(all.map(event => calendarDaySpan(event, day)).filter(Boolean))) {
          const button = eventButton(span.event), size = (span.end - span.start) / 60 * height;
          Object.assign(button.style, {top: `${span.start / 60 * height}px`, height: `${Math.max(size, 15)}px`,
            left: `calc(${span.lane / span.columns * 100}% + 3px)`, width: `calc(${100 / span.columns}% - 6px)`});
          if (size < 40) button.classList.add('calendar-short-event');
          if (size < 20) button.classList.add('calendar-tiny-event');
          if (size >= 80) button.classList.add('calendar-tall-event');
          const line = (className, textContent) => button.append(Object.assign(document.createElement('span'), {className, textContent}));
          if (size >= 40) line('calendar-event-time', calendarTimeRange(new Date(span.event.start), new Date(span.event.end)));
          if (size >= 60 && span.event.location) line('calendar-event-where', span.event.location);
          column.append(button);
        }
        grid.append(column);
        const cell = document.createElement('div');
        cell.className = 'calendar-all-day-cell';
        for (const event of all) {
          if (event.status === 'cancelled' || event.start?.length !== 10 || !(event.start <= day && day < event.end)) continue;
          allDayRow.hidden = false;
          cell.append(eventButton(event, true));
        }
        allDayRow.append(cell);
      }
    };
    const paint = () => {
      if (!current()) return;
      status.textContent = message || [...failures.values(), calendarStatuses.state.error].filter(Boolean).join(' · ') || (loading ? 'Loading events…' : '');
      if (unconnected && typeof testingModeEnabled === 'function' && testingModeEnabled()) {
        status.insertAdjacentHTML('beforeend', ` <a href="${CALENDAR_GUIDE_URL}" target="_blank" rel="noopener noreferrer">Calendar guide</a>`);
      }
      if (failed || failures.size) {
        status.append(Object.assign(document.createElement('button'), {type: 'button', className: 'btn-line btn-sm', textContent: 'Try again', onclick: reload}));
      }
      paintedHour = fitHour();
      paintGrid(paintedHour);
      painted = true;
      placeNow();
      syncScrollbar();
    };
    const cleanup = () => {
      clearInterval(clockTimer);
      observer?.disconnect();
    };
    dispose = () => {
      cleanup();
      monthPop?.close();
      calendarAttemptListeners.delete(updateUnconfirmed);
    };
    const tick = () => {
      if (!current()) return cleanup();
      if (zone !== calendarZone()) return reload();
      const now = new Date(), clock = $('.calendar-clock', page);
      clock.dateTime = now.toISOString();
      clock.textContent = calendarTime(now);
      clock.title = zone;
      placeNow();
      const day = calendarDateString(now);
      if (day === clockDay) return;
      clockDay = day;
      paintDates();
    };
    tick();
    clockTimer = setInterval(tick, 1000);
    observer = new ResizeObserver(() => {
      if (!current()) return cleanup();
      sizePage();
      if (countForWidth() !== count) return reload();
      if (fitHour() !== paintedHour) repaint?.();
      syncScrollbar();
    });
    observer.observe(host);
    // An appearing all-day row resizes only the grid.
    observer.observe($('.calendar-week', page));
    repaint = paint;
    paint();
    const grid = $('.calendar-week', page), range = first + '/' + count;
    if (range === scrollKey) grid.scrollTop = scrollTop;
    else {
      scrollKey = range;
      const now = sjParts(new Date()), hour = hourHeight();
      grid.scrollTop = now && dates.includes(now.date) && now.hour >= 17
        ? Math.max(0, (now.hour * 60 + Number(now.time.slice(3))) / 60 * hour - grid.clientHeight / 2) : 7 * hour;
    }
    void calendarStatuses.refresh();
    try {
      const result = await calendarDirectoryLoad();
      if (!current()) return;
      calendars = result.calendars;
      result.errors.forEach(e => failures.set(e.connection_id, `${e.connection_id}: ${e.message}`));
      $('.calendar-sources > div', page).innerHTML = calendars.map((calendar, index) => `<div class="calendar-source" data-calendar-tone="${calendarTone(index)}"><span class="calendar-dot" aria-hidden="true"></span><span class="calendar-source-name">${esc(calendar.name)}</span><span class="calendar-source-provider">${esc(calendar.provider_name || calendar.provider || '')}</span></div>`).join('');
      if (!result.configured) {
        message = 'No calendar connected yet.';
        unconnected = true;
        return paint();
      }
      await Promise.all(calendars.map(async calendar => {
        let cursor, more;
        const failure = `${calendar.connection_id}:${calendar.id}`;
        const load = async () => {
          if (more) more.disabled = true;
          try {
            const result = await calendarCall('calendar_events_list', {connection_id: calendar.connection_id, calendar_id: calendar.id,
              start: calendarDayStart(first).toISOString(), end: calendarDayStart(last).toISOString(), limit: 200, ...(cursor ? {cursor} : {})});
            if (!current()) return;
            for (const event of result.events) events.set(calendarStatusKey(calendarStatusTarget(event)), event);
            cursor = result.next_cursor;
            failures.delete(failure);
            if (!more) {
              more = Object.assign(document.createElement('button'), {type: 'button', className: 'btn-line btn-sm', onclick: load});
              $('.calendar-more', page).append(more);
            }
            more.textContent = `Load more from ${calendar.name}`;
            more.hidden = !cursor;
            more.disabled = false;
          } catch (error) {
            if (current()) {
              failures.set(failure, `${calendar.name}: ${error.message}`);
              if (more) more.disabled = false;
            }
          }
          paint();
        };
        await load();
      }));
      loading = false;
      paint();
    } catch (error) {
      if (!current()) return;
      message = error.message;
      failed = true;
      paint();
    }
  };
  const unsubscribe = calendarStatuses.subscribe(() => { if (active) repaint(); });
  const changed = () => { if (active && isCurrent()) void render(); };
  calendarChanges.add(changed);
  void render();
  return () => {
    active = false;
    calendarChanges.delete(changed);
    unsubscribe();
    dispose();
  };
}

const calendarRailHidden = (() => {
  let hidden = false;
  try { hidden = localStorage.getItem('qorqbot.calendarRailHidden') === '1'; } catch (_) {}
  return {get: () => hidden, set: value => {
    hidden = !!value;
    try { localStorage.setItem('qorqbot.calendarRailHidden', hidden ? '1' : '0'); } catch (_) {}
  }};
})();
function calendarRailSplit(page) {
  const layout = $('.calendar-layout', page), handle = $('.calendar-rail-split', page);
  if (!layout || !handle) return;
  // px: 180..480, leaving the days at least 380.
  const clamp = w => Math.round(Math.max(180, Math.min(480, (layout.clientWidth || Infinity) - 380, w)));
  let width = 208;
  const apply = w => {
    width = w;
    layout.style.setProperty('--calendar-rail', w + 'px');
    handle.setAttribute('aria-valuenow', String(w));
  };
  const keep = () => { try { localStorage.setItem('qorqbot.calendarRail', String(width)); } catch (_) {} };
  try {
    const stored = Number(localStorage.getItem('qorqbot.calendarRail'));
    if (stored) width = clamp(stored);
  } catch (_) {}
  apply(width);
  handle.setAttribute('aria-valuemin', '180');
  handle.setAttribute('aria-valuemax', '480');
  handle.onpointerdown = event => {
    if (event.button !== 0) return;
    event.preventDefault();
    const x = event.clientX, from = width;
    handle.setPointerCapture(event.pointerId);
    page.classList.add('calendar-rail-resizing');
    handle.onpointermove = move => apply(clamp(from + move.clientX - x));
    handle.onpointerup = handle.onpointercancel = () => {
      handle.onpointermove = handle.onpointerup = handle.onpointercancel = null;
      page.classList.remove('calendar-rail-resizing');
      keep();
    };
  };
  handle.ondblclick = () => {
    apply(208);
    keep();
  };
  handle.onkeydown = event => {
    const step = event.shiftKey ? 40 : 10, by = {ArrowLeft: -step, ArrowRight: step}[event.key];
    if (!by) return;
    event.preventDefault();
    apply(clamp(width + by));
    keep();
  };
}

// The attention strip's rows. An event appears an hour before it starts (all-day: at its day's start)
// and retires two hours after it ends; `appear` and `retire` are epoch ms.
async function calendarQueueLoad(now = Date.now()) {
  const start = new Date(now - 7 * 86400000).toISOString(), end = new Date(now + 7200000).toISOString();
  const result = await calendarDirectoryLoad();
  const calendars = result.calendars, events = [], errors = result.errors.map(e => `${e.connection_id}: ${e.message}`);
  await Promise.all(calendars.map(async calendar => {
    let cursor;
    try {
      do {
        const page = await calendarCall('calendar_events_list', {connection_id: calendar.connection_id, calendar_id: calendar.id, start, end, limit: 200, ...(cursor ? {cursor} : {})});
        events.push(...page.events);
        cursor = page.next_cursor;
      } while (cursor);
    } catch (error) {
      if (accessLost(error)) throw error;
      errors.push(`${calendar.name}: ${error.message}`);
    }
  }));
  const rows = new Map();
  for (const event of events) {
    if (event.status === 'cancelled' || typeof event.start !== 'string') continue;
    const allDay = event.start.length === 10;
    const appear = allDay ? +calendarDayStart(event.start) : new Date(event.start) - 3600000;
    if (!Number.isFinite(appear)) continue;
    // The key leads with the app-zone date so the server can drop old discards without reading a provider.
    const key = `calendar:${allDay ? event.start : calendarDateString(new Date(event.start))}:${JSON.stringify([event.connection_id, event.calendar_id, event.id, event.start])}`;
    const retire = 7200000 + +(allDay
      ? calendarDayStart(typeof event.end === 'string' && event.end.length === 10 ? event.end : calendarAddDays(event.start, 1))
      : new Date(typeof event.end === 'string' ? event.end : event.start));
    const name = calendars.find(c => c.id === event.calendar_id && c.connection_id === event.connection_id)?.name;
    rows.set(key, {key, event, appear, retire, label: `${event.title || 'Untitled event'} · ${calendarEventWhen(event)}${name ? ' · ' + name : ''}`});
  }
  const items = [...rows.values()].sort((a, b) => a.appear - b.appear || a.key.localeCompare(b.key));
  return {items, calendars, configured: result.configured, errors};
}

async function calendarSurface(title, origin, mount) {
  if (!window.focusExpansion?.open) {
    say('This cannot be opened here.', {at: origin, error: true});
    return null;
  }
  return window.focusExpansion.open({title, mount(host, session) {
    let disposed = false, busy = 0, dirty = () => false, cleanup = () => {}, prompt = null;
    const make = (tag, textContent = '') => Object.assign(document.createElement(tag), {textContent});
    const button = (textContent, className = 'btn-line btn-sm') => Object.assign(document.createElement('button'), {type: 'button', className, textContent});
    // A two-button question over the content; resolves true for `go`.
    const ask = (label, question, stay, go, after) => {
      const box = document.createElement('div'), content = host.firstElementChild;
      box.className = 'calendar-leave-choice';
      box.setAttribute('role', 'group');
      box.setAttribute('aria-label', label);
      const keep = button(stay, 'btn-main btn-sm'), other = button(go);
      box.append(make('p', question), keep, other);
      if (content) content.inert = true;
      host.append(box);
      let done;
      const promise = new Promise(resolve => {
        done = went => {
          box.remove();
          if (content) content.inert = false;
          after?.(went);
          resolve(went);
        };
      });
      keep.onclick = () => done(false);
      other.onclick = () => done(true);
      keep.focus();
      return {promise, done};
    };
    const leave = () => {
      if (busy || disposed) return false;
      if (!dirty()) return true;
      if (prompt) return false;
      const content = host.firstElementChild, focused = document.activeElement;
      prompt = ask('Unsaved calendar changes', 'Discard your unsaved changes?', 'Keep editing', 'Discard changes', discard => {
        prompt = null;
        if (discard) dirty = () => false;
        else if (focused?.isConnected && content?.contains(focused)) focused.focus();
      });
      return prompt.promise;
    };
    session.setBeforeLeave(leave);
    const surface = {
      session,
      current: () => !disposed && session.isCurrent(),
      setDirty: fn => { dirty = fn; },
      async show(spec) {
        cleanup();
        cleanup = () => {};
        dirty = () => false;
        if (!surface.current()) return;
        session.setTitle(spec.title);
        host.innerHTML = `<section class="calendar-focus-content"><div class="calendar-focus-body">${spec.body}</div><div class="mfoot calendar-focus-actions"></div></section>`;
        const el = host.firstElementChild, footer = $('.mfoot', el);
        for (const action of spec.actions || []) {
          const control = button(action.label, action.primary ? 'primary' : 'btn-line');
          control.onclick = async () => {
            if (busy) return;
            let next = false;
            if (!action.navigation) busy++;
            try { await action.onClick(() => { next = true; }, el); }
            finally { if (!action.navigation) busy--; }
            if (next && surface.current()) await spec.onBack();
          };
          footer.append(control);
        }
        cleanup = spec.onOpen?.(el) || (() => {});
      },
      async back(callback) { if (await leave() && surface.current()) await callback(); },
      async chooseAttempt() {
        const discard = await ask('Unconfirmed matching calendar change',
          'A matching calendar change is unconfirmed. Retry the original request or cancel.', 'Retry same request', 'Cancel').promise;
        return discard ? 'cancel' : 'retry';
      },
      async review(onBack = null) {
        let owner;
        try { owner = await calendarOwner(); }
        catch (error) {
          say(error.message, {at: host, error: true});
          return;
        }
        if (!surface.current()) return;
        const content = host.firstElementChild, panel = make('section');
        panel.className = 'calendar-recovery';
        panel.setAttribute('aria-label', 'Unconfirmed calendar changes');
        const intro = 'These changes may already have happened. Retry only the same request, or forget its local reminder.';
        const note = make('p', intro), list = make('div'), sessionRetry = button('Retry owner session'), back = button('Back');
        sessionRetry.hidden = true;
        panel.append(make('h2', 'Unconfirmed calendar changes'), note, list, sessionRetry, back);
        let panelActive = true, verification = 0;
        const stop = () => {
          panelActive = false;
          verification++;
          window.removeEventListener('focus', reverify);
        };
        session.onDispose(stop);
        back.onclick = () => {
          stop();
          panel.remove();
          if (content) content.inert = false;
          back.onclick = null;
          onBack?.();
        };
        if (content) content.inert = true;
        host.append(panel);
        const otherOwner = () => {
          list.replaceChildren();
          note.textContent = 'Owner session changed. Reopen this list.';
        };
        const paint = () => {
          list.replaceChildren();
          for (const attempt of calendarOwnerAttempts(owner)) {
            const row = make('div');
            row.className = 'calendar-recovery-row';
            const retry = button('Retry same request'), forget = button('Forget'), error = make('p');
            error.setAttribute('role', 'alert');
            retry.onclick = async () => {
              if (busy) return;
              busy++;
              const check = verification, latest = () => panelActive && check === verification;
              const lock = value => { retry.disabled = forget.disabled = back.disabled = value; };
              lock(true);
              try {
                if (await calendarOwner() !== owner) return otherOwner();
                await calendarRunAttempt(attempt, () => {});
                if (surface.current() && latest()) paint();
              } catch (e) {
                if (!latest()) return;
                if (!calendarAttempts.has(attempt.id)) paint();
                else error.textContent = e.message;
              } finally {
                busy--;
                lock(false);
              }
            };
            forget.onclick = async () => {
              try {
                if (await calendarOwner() !== owner) return otherOwner();
                calendarAttempts.delete(attempt.id);
                calendarAttemptsChanged();
                paint();
              } catch (e) { error.textContent = e.message; }
            };
            row.append(make('p', `${attempt.title} · ${attempt.start} · ${attempt.calendar} · ${attempt.operation}`), retry, forget,
              make('small', 'Forgetting removes only this local reminder; it does not undo or cancel the calendar operation.'), error);
            list.append(row);
          }
        };
        const reverify = async () => {
          const check = ++verification, stale = () => !panelActive || check !== verification;
          list.replaceChildren();
          sessionRetry.hidden = true;
          note.textContent = 'Verifying owner session…';
          try {
            const verified = await calendarOwner();
            if (stale()) return;
            owner = verified;
            note.textContent = intro;
            paint();
          } catch (error) {
            if (stale()) return;
            note.textContent = error.message;
            sessionRetry.hidden = false;
          }
        };
        sessionRetry.onclick = reverify;
        window.addEventListener('focus', reverify);
        paint();
        back.focus();
      },
      async close() { await session.close(); },
      setBusy(value) { busy += value ? 1 : -1; }
    };
    session.onDispose(() => {
      disposed = true;
      prompt?.done(false);
      cleanup();
      if (origin?.isConnected) origin.focus();
    });
    void mount(surface);
  }});
}

function calendarReviewOpen(origin) {
  return calendarSurface('Unconfirmed calendar changes', origin, async surface => {
    await surface.show({title: 'Unconfirmed calendar changes', body: '', actions: []});
    await surface.review(() => surface.close());
  });
}

// Epoch ms; an event without a usable end ends when it starts.
function calendarEventSpan(event) {
  const instant = value => +(value.length === 10 ? calendarDayStart(value) : new Date(value));
  const start = instant(event.start);
  const end = typeof event.end === 'string' && event.end ? instant(event.end) : start;
  return {start, end: Number.isFinite(end) ? end : start};
}
function calendarCardNotice(event, calendar, now = Date.now()) {
  const {start, end} = calendarEventSpan(event);
  const span = ms => {
    const minutes = Math.max(1, Math.round(ms / 60000)), hours = Math.round(minutes / 60);
    return minutes < 60 ? `${minutes} min` : `${hours} ${hours === 1 ? 'hour' : 'hours'}`;
  };
  const lead = now >= end ? `Ended ${span(now - end)} ago` : now >= start ? 'Happening now'
    : start - now <= 3600000 ? `Starts in ${span(start - now)}`
    : `Starts at ${event.start.length === 10 ? calendarDateLabel(event.start) : calendarTime(new Date(event.start))}`;
  return [lead, calendarEventWhen(event), calendar?.name || '', now >= end ? 'did it happen?' : ''].filter(Boolean).join(' · ');
}
function calendarToastLine(event, now = Date.now()) {
  const lead = calendarCardNotice(event, null, now).split(' · ')[0];
  return `${lead} · ${event.start.length === 10 ? 'All day' : calendarTimeRange(new Date(event.start), new Date(event.end))}`;
}
function calendarCardBody(event, calendar, attendee, now = Date.now()) {
  const ended = now >= calendarEventSpan(event).end;
  const own = new Set((calendar?.organizers || []).map(address => address.toLowerCase()));
  const guests = (event.attendees || []).filter(a => !own.has(String(a.email).toLowerCase()));
  const where = calendarLinkify.place(event, ' · ');
  const body = (event.description ? `<div class="calendar-description">${calendarLinkify(event.description)}</div>` : '')
    + (guests.length ? `<p>With ${guests.map(a => `${esc(calendarDisplayAddress(a.email))} (${esc(calendarGuestLabel(a.status).toLowerCase())})`).join(', ')}</p>` : '')
    + (where ? `<p>${where}</p>` : '');
  const primary = 'sg-approve sg-primary-action';
  const check = '<svg width="12" height="12" viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 7.5l3 3 6-7"/></svg>';
  const button = (label, attrs, cls = 'sg-reject') => `<button type="button" class="${cls}" ${attrs}>${cls === primary ? check : ''}${esc(label)}</button>`;
  const mark = (label, value, cls) => button(label, `data-calendar-status-choice="${value}"`, cls);
  const marks = mark('Rescheduled', 'rescheduled')
    + (ended ? mark("Didn't happen", 'cancelled') + mark('It happened', 'completed', primary) : mark('Cancelled', 'cancelled'));
  const actions = (attendee?.status === 'needsAction' ? calendarGuestLabel.replies.map(([value, label]) => button(label, `data-card-respond="${value}"`)).join('') : '')
    + (event.series_id && event.series_id !== event.id ? button('Open series', 'data-card-series') : '')
    + (calendar?.writable ? button('Delete', 'data-card-delete') + (ended ? '' : button('Edit event', 'data-card-edit')) : '')
    + (ended ? '' : button('Got it', 'data-card-ack', primary));
  return `<div class="sg-focus sg-body sg-single"><div class="sg"><section class="sg-toread"><div class="sg-rows">
    <article class="sg-row sg-open" data-state="pending" data-input="1" data-kind="acknowledge"><div class="sg-detail"><div class="sg-detail-body">
      <div class="sg-attention-meta"><p class="sg-notice">${esc(calendarCardNotice(event, calendar, now))}</p></div>
      ${body ? `<div class="sg-preview"><div class="sg-report">${body}</div></div>` : ''}
      <p class="sg-notice calendar-status-note" role="status"></p><p class="ferr calendar-detail-error" role="alert"></p>
    </div><div class="sg-detail-footer"><div class="calendar-card-marks" role="group" aria-label="Your note on this event"><p><strong>Your note on this event</strong> Only for you; guests aren’t notified.</p><div class="sg-actions">${marks}</div></div>
      <div class="sg-feedbackwrap"><textarea class="sg-feedback calendar-comment" rows="1" spellcheck="true" aria-label="Comment (optional)" placeholder="Add a comment…"></textarea></div>
      ${actions ? `<div class="sg-actionarea"><div class="sg-actions">${actions}</div></div>` : ''}</div></div></article></div></section></div></div>`;
}

// opts.card shows the card; opts.onDone runs after a status is saved or "Got it".
async function calendarOpen(event, calendars, refresh, clicked = event, origin = document.activeElement, opts = {}) {
  const statusTarget = calendarStatusTarget(clicked);
  return calendarSurface(event.title || 'Event', origin, async surface => {
    let generation = 0;
    const complain = (el, text) => { $('.calendar-detail-error', el).textContent = text; };
    const close = () => surface.close();
    const detail = async requested => {
      const mine = ++generation;
      await surface.show({title: 'Event', body: '<p role="status">Loading event…</p>', actions: []});
      try {
        const result = await calendarCall('calendar_event_get', {connection_id: requested.connection_id, calendar_id: requested.calendar_id, event_id: requested.id});
        if (!surface.current() || mine !== generation) return;
        event = result.event;
        const calendar = calendars.find(c => c.id === event.calendar_id && c.connection_id === event.connection_id);
        const attendee = event.attendees.find(a => calendar?.organizers?.some(address => address.toLowerCase() === a.email.toLowerCase()));
        const reply = response => calendarAttempt('calendar_event_respond', {...calendarTarget(event), attendee: attendee.email, response}, newRequestId(), clicked, calendar);
        // Buttons stay locked once sent, unless `done` answers false.
        const submit = async (el, selector, attempt, done) => {
          const lock = value => el.querySelectorAll(selector).forEach(button => button.disabled = value);
          lock(true);
          try { if (await calendarSubmitAttempt(attempt, refresh, surface) && await done() !== false) return; }
          catch (error) { complain(el, error.message); }
          lock(false);
        };
        const series = event.series_id && event.series_id !== event.id;
        const openSeries = () => detail({...event, id: event.series_id});
        const edit = () => calendarEdit(event, calendars, refresh, null, surface, () => detail(event), clicked);
        const remove = () => {
          const attempt = calendarAttempt('calendar_event_delete', calendarTarget(event), newRequestId(), clicked, calendar);
          return surface.show({title: 'Delete event?', onBack: close,
            body: `<p>${esc(event.title)}${event.recurrence.length ? ' (whole series)' : ''}</p><p>Guests receive the provider’s cancellation notice.</p><p class="calendar-detail-error" role="alert"></p>`,
            actions: [{label: 'Cancel', navigation: true, onClick: () => surface.back(() => detail(event))},
              {label: 'Delete', primary: true, onClick: (done, el) => submit(el, '.mfoot .primary', attempt, done)}]});
        };
        if (opts.card) {
          let sent = null;
          // Files the typed comment into Context; false keeps the card open to try again.
          const fileComment = async el => {
            const field = $('.calendar-comment', el), text = field?.value.trim() || '';
            if (!text) return true;
            const own = new Set((calendar?.organizers || []).map(address => address.toLowerCase())), guests = new Map();
            for (const a of event.attendees || []) {
              const name = calendarDisplayAddress(a.email).trim(), key = name.toLowerCase();
              if (name && !own.has(key) && !guests.has(key)) guests.set(key, name);
            }
            const day = event.start.length === 10 ? event.start : calendarDateString(new Date(event.start));
            const payload = {text: text + (guests.size ? `\n\nGuests: ${[...guests.values()].join(', ')}` : ''), notes: `Meeting notes: ${event.title || 'Event'}, ${day}`};
            const signature = JSON.stringify(payload);
            if (sent?.signature !== signature) sent = {signature, key: newRequestId()};
            try {
              const result = await post('/root/context/upload', {...payload, idempotency_key: sent.key});
              if (!result || result.error) throw new Error(result?.error || '');
            } catch (error) {
              complain(el, `Comment not saved. ${error.message || 'Try again.'}`);
              return false;
            }
            sent = null;
            field.value = '';
            say('Comment added to the Context queue.', {at: el});
            return true;
          };
          await surface.show({title: event.title || 'Event', body: calendarCardBody(event, calendar, attendee), actions: [], onBack: close, onOpen: el => {
            const area = el.closest('.agfocus-surface'), field = $('.calendar-comment', el);
            area?.classList.add('agfocus-review-open');
            field.addEventListener('input', () => {
              field.style.height = '';
              if (field.offsetParent && field.scrollHeight > field.clientHeight) field.style.height = field.scrollHeight + field.offsetHeight - field.clientHeight + 'px';
            });
            const finish = async () => {
              if (!await fileComment(el)) return;
              try { await opts.onDone?.(); } catch (error) { say(error.message, {at: el, error: true}); }
              await surface.close();
            };
            const unsubscribe = calendarStatusEditor(el, statusTarget, surface, clicked, calendar, finish);
            const on = (attr, handler) => el.querySelectorAll(`[${attr}]`).forEach(button => { button.onclick = handler; });
            on('data-card-ack', finish);
            on('data-card-respond', click => void submit(el, '.sg-actions button', reply(click.currentTarget.dataset.cardRespond), async () => {
              if (!await fileComment(el)) return false;
              await surface.close();
            }));
            on('data-card-series', () => void surface.back(openSeries));
            on('data-card-delete', () => void surface.back(remove));
            on('data-card-edit', () => void surface.back(edit));
            return () => {
              unsubscribe?.();
              area?.classList.remove('agfocus-review-open');
            };
          }});
          return;
        }
        const replies = attendee ? calendarGuestLabel.replies.map(([response, label]) => {
          const attempt = reply(response);
          return {label, onClick: (done, el) => submit(el, '.mfoot button', attempt, done)};
        }) : [];
        const go = (label, action, primary) => ({label, primary, navigation: true, onClick: () => surface.back(action)});
        const recurring = !!event.series_id || event.recurrence.length > 0;
        await surface.show({title: event.title || 'Event', body: calendarDetailBody(event, calendar, attendee, recurring, statusTarget),
          onOpen: el => calendarStatusEditor(el, statusTarget, surface, clicked, calendar), onBack: close,
          actions: [...replies, ...(series ? [go('Open series', openSeries)] : []),
            ...(calendar?.writable ? [go('Delete', remove), go('Edit', edit, true)] : [])]});
      } catch (error) {
        if (surface.current() && mine === generation) {
          await surface.show({title: 'Event', body: `<p class="calendar-detail-error" role="alert">${esc(error.message)}</p>`, onBack: close,
            actions: [{label: 'Retry', onClick: () => detail(requested)}]});
        }
      }
    };
    await detail(event);
  });
}

function calendarStatusEditor(el, target, surface, clicked, calendar, onSaved = null) {
  const pills = Array.from(el.querySelectorAll('[data-calendar-status-choice]')), note = $('.calendar-status-note', el);
  let displayed = calendarStatuses.get(target), busy = false, lastPayload, attempt;
  const status = () => displayed?.status || 'pending', revision = () => displayed?.revision || 0;
  const paint = (disabled, chosen) => {
    for (const pill of pills) {
      pill.disabled = disabled;
      pill.setAttribute('aria-pressed', String(pill.dataset.calendarStatusChoice === chosen));
    }
  };
  const sync = () => {
    const {known, denied, error} = calendarStatuses.state;
    if (!known || denied) {
      paint(true, null);
      note.textContent = denied ? error : `Status unknown. ${error || 'Not loaded yet.'}`;
      if (denied || $('[data-calendar-status-retry]', el)) return;
      const retry = Object.assign(document.createElement('button'), {type: 'button', className: 'btn-line btn-sm', textContent: 'Retry'});
      retry.dataset.calendarStatusRetry = '';
      retry.onclick = async () => {
        retry.disabled = true;
        await calendarStatuses.refresh();
        retry.disabled = false;
        sync();
      };
      note.after(retry);
      return;
    }
    const fresh = calendarStatuses.get(target);
    if (!busy && (fresh?.revision || 0) !== revision()) {
      displayed = fresh;
      note.textContent = '';
    }
    if (note.textContent.startsWith('Status unknown')) note.textContent = '';
    $('[data-calendar-status-retry]', el)?.remove();
    paint(busy, status());
  };
  const choose = async chosen => {
    const {known, denied} = calendarStatuses.state;
    if (busy || !known || denied) return;
    if (chosen === status()) return onSaved?.();
    const payload = JSON.stringify([target, chosen, revision()]);
    if (payload !== lastPayload) {
      lastPayload = payload;
      attempt = calendarAttempt('personal_status', {target, status: chosen, revision: revision()}, newRequestId(), clicked, calendar);
    }
    let saved = false;
    busy = true;
    surface.setBusy(true);
    note.textContent = 'Saving…';
    sync();
    try {
      if (!await calendarSubmitAttempt(attempt, null, surface)) {
        note.textContent = 'Retry cancelled; the outcome remains unconfirmed.';
        return;
      }
      displayed = calendarStatuses.get(target);
      note.textContent = `Saved: ${calendarStatusLabels[displayed.status]}.`;
      saved = true;
    } catch (error) {
      if (calendarStatuses.state.denied) note.textContent = calendarStatuses.state.error;
      else if (error?.httpStatus === 409 || /conflict|stale|revision|precondition/i.test(String(error?.code || ''))) {
        await calendarStatuses.refresh();
        displayed = calendarStatuses.get(target);
        note.textContent = calendarStatuses.state.known && !calendarStatuses.state.error
          ? `Changed elsewhere. Now ${calendarStatusLabels[status()]}; choose again to change it.`
          : 'Changed elsewhere and the current status couldn’t be loaded. Retry.';
      } else {
        note.textContent = calendarDefiniteFailure(error) ? `Not saved: ${error.message} Click the status again to retry.`
          : `Couldn’t confirm the save. ${error.message || ''} Click the status again to retry.`;
      }
    } finally {
      busy = false;
      surface.setBusy(false);
      sync();
    }
    if (saved) await onSaved?.();
  };
  for (const pill of pills) pill.onclick = () => choose(pill.dataset.calendarStatusChoice);
  if (!calendarStatuses.state.known && !calendarStatuses.state.denied) void calendarStatuses.refresh();
  sync();
  return calendarStatuses.subscribe(() => { if (!busy) sync(); });
}

function calendarEdit(event, calendars, refresh, origin = document.activeElement, surface = null, back = null, clicked = event) {
  if (!surface) return calendarSurface('Edit event', origin, opened => calendarEdit(event, calendars, refresh, origin, opened, () => opened.close()));
  const writable = calendars.filter(c => c.writable);
  const calendar = calendars.find(c => c.id === event.calendar_id && c.connection_id === event.connection_id);
  const start = event.start, allDay = start.length === 10, end = allDay ? calendarAddDays(event.end, -1) : event.end;
  const recurrence = event.recurrence.join('\n');
  const reminder = event.default_reminders ? 'default' : event.reminders.join(',');
  const options = (list, chosen, other) => {
    if (!list.some(([value]) => value === chosen)) list.push([chosen, other]);
    return list.map(([value, label]) => `<option value="${esc(value)}" ${value === chosen ? 'selected' : ''}>${label}</option>`).join('');
  };
  const reminders = [['default', 'Calendar default'], ['', 'None'], ['5', '5 minutes before'], ['10', '10 minutes before'], ['30', '30 minutes before'], ['60', '1 hour before'], ['1440', '1 day before']];
  if (!event.default_reminders) reminders.shift();
  const type = allDay ? 'date' : 'datetime-local';
  let initial, lastPayload, attempt;
  const complain = (el, text) => { $('.calendar-detail-error', el).textContent = text; };
  const save = async (done, el) => {
    const form = $('form', el), f = form.elements;
    if (!form.reportValidity()) return;
    const values = Object.fromEntries(new FormData(form)), changes = {};
    const differs = name => values[name] !== initial[name];
    for (const name of ['title', 'location', 'description']) if (differs(name)) changes[name] = values[name];
    if (differs('start') || differs('end') || differs('allDay')) {
      try {
        // Unchanged instants keep their seconds and the second pass of a repeated DST hour.
        for (const name of ['start', 'end']) {
          changes[name] = f.allDay.checked ? (name === 'end' ? calendarAddDays(values.end, 1) : values.start)
            : !differs(name) && !differs('allDay') ? event[name] : calendarInputInstant(values[name]);
        }
        if (new Date(changes.end) <= new Date(changes.start)) throw new Error('Event end must follow start.');
      } catch (error) { return complain(el, error.message); }
      if (!f.allDay.checked) changes.timezone = event.timezone || calendarZone();
    }
    if (differs('attendees')) changes.attendees = values.attendees.split(',').map(s => s.trim()).filter(Boolean);
    if (differs('recurrence')) changes.recurrence = values.recurrence ? values.recurrence.split('\n') : [];
    if (changes.recurrence?.length && !f.allDay.checked && !changes.timezone) changes.timezone = event.timezone || calendarZone();
    if (differs('reminders') && values.reminders !== 'default') changes.reminders = values.reminders ? values.reminders.split(',').map(Number) : [];
    if (f.meet.checked && calendar.provider === 'google') changes.google_meet = true;
    const finish = () => {
      surface.setDirty(() => false);
      done();
    };
    if (!Object.keys(changes).length) return finish();
    const args = {...calendarTarget(event), changes}, payload = JSON.stringify(args);
    let owner;
    try { owner = await calendarOwner(); } catch (error) { return complain(el, error.message); }
    if (payload !== lastPayload) {
      lastPayload = payload;
      attempt = calendarAttempt('calendar_event_update', args, newRequestId(), clicked, calendar);
      attempt.owner = owner;
    }
    const button = $('.mfoot .primary', el);
    button.disabled = true;
    try {
      if (await calendarSubmitAttempt(attempt, refresh, surface)) finish();
      else button.disabled = false;
    } catch (error) {
      complain(el, error.message);
      button.disabled = false;
    }
  };
  return surface.show({title: 'Edit event', onBack: () => surface.close(), body: `<form class="calendar-form">
    <label>Calendar<select class="inp" aria-label="Calendar" name="calendar" disabled>${writable.map(c => `<option value="${calendars.indexOf(c)}" ${c === calendar ? 'selected' : ''}>${esc(c.name)} (${esc(c.provider)})</option>`).join('')}</select></label>
    <label>Invitation from<select class="inp" aria-label="Invitation from" name="organizer" disabled></select></label>
    <label>Title<input class="inp" name="title" required maxlength="1000" value="${esc(event.title || '')}"></label>
    <label class="calendar-inline"><input type="checkbox" name="allDay" ${allDay ? 'checked' : ''}> All day</label>
    <div class="calendar-form-pair"><label>Start<input class="inp" name="start" required type="${type}" value="${calendarLocalInput(start)}"></label>
    <label>End<input class="inp" name="end" required type="${type}" value="${calendarLocalInput(end)}"></label></div>
    <label>Location or meeting link<input class="inp" name="location" value="${esc(event.location || '')}"></label>
    <label>Guests<input class="inp" name="attendees" placeholder="Email addresses, separated by commas" value="${esc(event.attendees.map(a => a.email).join(', '))}"></label>
    <div class="calendar-form-pair"><label>Repeat<select class="inp" aria-label="Repeat" name="recurrence">${options([['', 'Does not repeat'], ['RRULE:FREQ=DAILY', 'Every day'], ['RRULE:FREQ=WEEKLY', 'Every week'], ['RRULE:FREQ=MONTHLY', 'Every month']], recurrence, 'Current repeat pattern')}</select></label>
    <label>Reminder<select class="inp" aria-label="Reminder" name="reminders">${options(reminders, reminder, 'Current reminders')}</select></label></div>
    <label class="calendar-inline" data-meet-option><input type="checkbox" name="meet"> Add Google Meet link</label>
    <label>Description<textarea class="inp" name="description">${esc(event.description || '')}</textarea></label>
    <p class="calendar-detail-error" role="alert"></p><button type="button" class="btn-line btn-sm" data-calendar-review>Review unconfirmed changes</button></form>`,
    actions: [{label: 'Cancel', navigation: true, onClick: () => surface.back(back)}, {label: 'Save', primary: true, onClick: save}],
    onOpen: el => {
      const form = $('form', el), f = form.elements;
      const snapshot = () => JSON.stringify(Object.fromEntries(new FormData(form)));
      $('[data-calendar-review]', el).onclick = () => surface.review();
      const update = () => {
        f.organizer.innerHTML = `<option>${esc(event.organizer)}</option>`;
        $('[data-meet-option]', el).hidden = calendar.provider !== 'google' || !!event.meet_url;
        f.meet.checked = false;
      };
      update();
      f.calendar.onchange = update;
      let timed = null;
      f.allDay.onchange = () => {
        const on = f.allDay.checked, from = f.start.value, to = f.end.value;
        f.start.type = f.end.type = on ? 'date' : 'datetime-local';
        if (on) {
          const first = from.slice(0, 10), day = to.slice(0, 10);
          timed = {start: from, end: to, first, last: to.startsWith('00:00', 11) && day > first ? calendarAddDays(day, -1) : day};
          f.start.value = timed.first;
          f.end.value = timed.last;
        } else {
          const same = timed?.first === from && timed?.last === to;
          f.start.value = same ? timed.start : from + 'T10:00';
          f.end.value = same ? timed.end : to + 'T11:00';
        }
      };
      initial = Object.fromEntries(new FormData(form));
      surface.setDirty(() => snapshot() !== JSON.stringify(initial));
      form.onsubmit = e => {
        e.preventDefault();
        $('.mfoot .primary', el).click();
      };
    }});
}
