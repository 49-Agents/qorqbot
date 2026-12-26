// A test reads this source: add no operation that changes anything.
T_VIEW_LABEL.scheduled = 'Scheduled';
T_VIEW_ICON.scheduled = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>';

const SCHED_VIEWS = [
  {id: 'upcoming', label: 'Upcoming', empty: 'Nothing scheduled.'},
  {id: 'repeating', label: 'Repeating', empty: 'Nothing repeats.'},
  {id: 'history', label: 'History', empty: 'Nothing has run yet.'},
];
const SCHED_KIND_LABEL = {session: 'Session', broadcast: 'Broadcast', reminder: 'Reminder', routine: 'Routine', send: 'Message',
  task_snooze: 'Snoozed task', task_due: 'Task due date', system: 'System'};
const SCHED_COLLAPSE_LABEL = {
  browser_cleanup: count => count === 1 ? 'Daily tab cleanup' : `${count} daily tab cleanups`,
  calendar_alert: (count, only) => count === 1 ? only : `${count} calendar alerts`,
};
const SCHED_ENDED = ['ended', 'cancelled', 'dismissed', 'retired'];
const SCHED_DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

function scheduledSafeEsc(value) {
  if (typeof esc === 'function') return esc(value);
  return String(value ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
}
function scheduledOperationalZone(data) {
  return data?.operational_timezone || (typeof SJ_ZONE === 'string' && SJ_ZONE) || 'UTC';
}
function scheduledZoneParts(value, zoneName) {
  const date = value instanceof Date ? value : new Date(value);
  if (!Number.isFinite(date.getTime())) return null;
  const read = timeZone => Object.fromEntries(new Intl.DateTimeFormat('en-US',
    {timeZone, year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: '2-digit', hour12: true})
    .formatToParts(date).map(part => [part.type, part.value]));
  let parts;
  try { parts = read(zoneName || 'UTC'); } catch (_) { parts = read('UTC'); }
  const {year, month, day, hour, minute = '00', dayPeriod = ''} = parts;
  const period = dayPeriod.toUpperCase(), exactTime = `${hour}:${minute} ${period}`.trim();
  return {dateKey: `${year.padStart(4, '0')}-${month.padStart(2, '0')}-${day.padStart(2, '0')}`,
    monthLabel: `${'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split(' ')[month - 1] || month} ${day}`,
    shortTime: minute === '00' ? `${hour} ${period}`.trim() : exactTime, exactTime};
}
function scheduledAddDays(dateKey, days) {
  const date = new Date(`${dateKey}T12:00:00Z`);
  date.setUTCDate(date.getUTCDate() + days);
  return date.toISOString().slice(0, 10);
}
function scheduledIsDate(value) { return /^\d{4}-\d{2}-\d{2}$/.test(String(value || '')); }
function scheduledFormatDateOnly(value) {
  if (!scheduledIsDate(value)) return String(value || '');
  const [year, month, day] = String(value).split('-').map(Number);
  return new Date(Date.UTC(year, month - 1, day, 12)).toLocaleDateString('en-US', {month: 'short', day: 'numeric', timeZone: 'UTC'});
}
function scheduledRepeats(item) { return ['cron', 'interval'].includes(item?.when_raw?.kind); }

// The server's clock words are in the item's zone; they are moved to `zoneName`.
function scheduledWhenWords(item, zoneName) {
  const text = String(item?.when_words || '').trim();
  if (!text || /^Wakes up at scheduled time$/i.test(text)) return '';
  const due = /^Due\s+(\d{4}-\d{2}-\d{2})$/.exec(text);
  if (due) return `Due ${scheduledFormatDateOnly(due[1])}`;
  const unmoved = () => `${text} (${item.timezone})`;
  let shift = 0;
  if (item.timezone && zoneName && item.timezone !== zoneName) {
    const next = Date.parse(item.next_at), instant = Number.isFinite(next) ? next : Date.now();
    // minutes ahead of UTC at that instant
    const offset = timeZone => {
      try {
        const t = Object.fromEntries(new Intl.DateTimeFormat('en-US',
          {timeZone, hourCycle: 'h23', year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: 'numeric'})
          .formatToParts(new Date(instant)).map(part => [part.type, Number(part.value)]));
        return Math.round((Date.UTC(t.year, t.month - 1, t.day, t.hour, t.minute) - instant) / 60000);
      } catch (_) { return null; }
    };
    const from = offset(item.timezone), to = offset(zoneName);
    if (from == null || to == null) return unmoved();
    shift = to - from;
  }
  const move = clock => {
    const [h, m] = clock.split(':').map(Number), total = h * 60 + m + shift;
    return {day: Math.floor(total / 1440), minutes: ((total % 1440) + 1440) % 1440};
  };
  const words = minutes => {
    const h = Math.floor(minutes / 60), m = minutes % 60;
    return `${h % 12 || 12}${m ? ':' + String(m).padStart(2, '0') : ''} ${h >= 12 ? 'PM' : 'AM'}`;
  };
  const at = clock => words(move(clock).minutes);
  const stepped = /^Cron (\d+) (\d+)-(\d+)\/(\d+) \* \* \*$/.exec(text);
  if (stepped) return `Every ${stepped[4]} hours, ${at(`${stepped[2]}:${stepped[1]}`)} to ${at(`${stepped[3]}:${stepped[1]}`)}`;
  if (/^Cron\s+/i.test(text)) return 'Repeats';
  const range = /^Daily every hour (\d{1,2}:\d{2})–(\d{1,2}:\d{2})$/.exec(text);
  if (range) return `Hourly, ${at(range[1])} to ${at(range[2])}`;
  const fixed = /^(.+) at (\d{1,2}:\d{2}(?:, \d{1,2}:\d{2})*)$/.exec(text);
  if (!fixed) return text;
  const moved = fixed[2].split(', ').map(move);
  const list = moved.map(t => t.minutes).sort((x, y) => x - y).map(words);
  const times = list.length < 3 ? list.join(' and ') : `${list.slice(0, -1).join(', ')} and ${list[list.length - 1]}`;
  if (fixed[1] === 'Daily') return `Daily at ${times}`;
  const days = fixed[1].split(', ').map(day => SCHED_DAYS.indexOf(day));
  if (days.includes(-1) || moved.some(t => t.day !== moved[0].day)) return unmoved();
  return `${days.map(day => SCHED_DAYS[(day + moved[0].day + 7) % 7]).join(', ')} at ${times}`;
}
function scheduledCadence(item, zoneName) {
  if (!scheduledRepeats(item)) return '';
  const words = scheduledWhenWords(item, zoneName);
  const [, lead, times] = /^(.+?) at (.+)$/.exec(words) || [];
  if (!lead || times.startsWith(':')) return words;
  const count = times.split(/, | and /).length;
  if (lead === 'Daily') return count > 1 ? `${count} times a day` : 'Daily';
  return lead.includes(',') ? lead : 'Weekly';
}
function scheduledFormatInstantWords(value, zoneName) {
  if (!value) return '';
  if (scheduledIsDate(value)) return scheduledFormatDateOnly(value);
  const parts = scheduledZoneParts(value, zoneName);
  return parts ? `${parts.monthLabel}, ${parts.exactTime}` : '';
}
function scheduledSummary(summary) {
  const text = String(summary || '').trim();
  return /^Generation \d+$/.test(text) ? '' : text;
}
function scheduledFormatLastWords(item, zoneName, now = Date.now()) {
  const last = item?.last_firing;
  if (!last || typeof last !== 'object') return '';
  const outcome = String(last.outcome || '').trim();
  const verb = outcome === 'failed' || outcome === 'claim_failed' ? 'last failed'
    : outcome.startsWith('skipped') ? 'last skipped'
    : outcome === 'running' ? 'running'
    : (item.kind === 'reminder' || item.kind === 'broadcast') && ['published', 'sent', 'delivered', 'pending', 'dismissed', 'snoozed', 'mixed'].includes(outcome) ? 'last sent'
    : !outcome || ['done', 'succeeded', 'filed'].includes(outcome) ? 'last ran'
    : `last ${outcome.replace(/_/g, ' ')}`;
  const parts = last.at ? scheduledZoneParts(last.at, zoneName) : null, today = scheduledZoneParts(now, zoneName);
  let when = '';
  if (parts && today) {
    when = parts.dateKey === today.dateKey ? parts.shortTime
      : `${parts.dateKey === scheduledAddDays(today.dateKey, -1) ? 'yesterday' : `${parts.monthLabel},`} ${parts.shortTime}`;
  }
  const summary = scheduledSummary(last.summary), via = /^via\s+(.+)$/i.exec(summary)?.[1].trim();
  const channel = via === undefined ? '' : `via ${via.charAt(0).toUpperCase()}${via.slice(1)}`;
  const detail = via === undefined && summary !== item.status_reason ? summary.slice(0, 80) : '';
  const lead = [verb, when, channel].filter(Boolean).join(' ').replace(/\s+/g, ' ').trim();
  return [lead, detail, scheduledFormatLastWords.cost(last.cost_usd)].filter(Boolean).join(' · ');
}

scheduledFormatLastWords.cost = cost => typeof cost === 'number' ? `$${cost.toFixed(4)}` : '';

function scheduledAvatarHtml(actor) {
  if (typeof identityAvatar !== 'function') return '';
  const name = actor?.name || 'Unknown', kind = actor?.kind;
  let avatar = 'unknown', meta = {...actor};
  if (kind === 'human') avatar = 'founder';
  else if (kind === 'agent' || kind === 'agent_type') {
    avatar = 'agent';
    const profile = typeof globalAgentProfile === 'function' ? globalAgentProfile(actor.id) : null;
    const role = kind === 'agent_type' ? name.toLowerCase() : undefined;
    meta = {...(role ? {role_id: role} : null), ...meta, ...profile, ...(actor.id ? {agent_id: actor.id} : null)};
  } else if (kind === 'system') {
    avatar = 'agent';
    const lower = name.toLowerCase();
    const role = lower.includes('learning') ? 'learning-applier' : lower.includes('watcher') ? 'watcher' : undefined;
    meta = {...(role ? {role_id: role} : {icon: 'cpu'}), ...meta};
  }
  return identityAvatar(avatar, name, meta, name, false);
}
function scheduledWhoHtml(who) {
  const e = scheduledSafeEsc;
  const list = (Array.isArray(who) ? who : []).filter(w => w && w.name);
  if (!list.length) return '<span class="sched-who"></span>';
  return `<span class="sched-who" title="${e(list.map(w => w.name).join(', '))}">${scheduledAvatarHtml(list[0])}<span class="sched-who-name">${e(list[0].name)}</span>${list.length > 1 ? `<span class="sched-who-more">+${list.length - 1}</span>` : ''}</span>`;
}
scheduledWhoHtml.names = who => (who || []).map(w => w?.name).filter(Boolean).join(', ');
function scheduledFilterMatches(item, filters) {
  if (!item || typeof item !== 'object') return false;
  return !filters?.agent || (Array.isArray(item.who) ? item.who : []).some(w => w && w.id === filters.agent);
}
function scheduledNextAt(item) { return item.next_at || (Array.isArray(item.next_times) && item.next_times[0]) || null; }
function scheduledDayKey(value, zoneName) {
  return scheduledIsDate(value) ? value : scheduledZoneParts(value, zoneName)?.dateKey || '';
}
function scheduledDayLabel(dayKey, todayKey) {
  for (const [offset, label] of [[0, 'Today'], [1, 'Tomorrow'], [-1, 'Yesterday']]) {
    if (dayKey === scheduledAddDays(todayKey, offset)) return label;
  }
  return `${SCHED_DAYS[new Date(`${dayKey}T12:00:00Z`).getUTCDay()]}, ${scheduledFormatDateOnly(dayKey)}`;
}
function scheduledTitle(item) {
  const name = String(item.name || item.text || item.id || '');
  const lead = `${item.who?.[0]?.name || ''}: `;
  if (lead.length < 3 || !name.startsWith(lead) || name.length === lead.length) return name;
  return name.charAt(lead.length).toUpperCase() + name.slice(lead.length + 1);
}
function scheduledItemDetails(item, zoneName, now) {
  const words = scheduledWhenWords(item, zoneName);
  const next = [...new Set([scheduledNextAt(item), ...(item.next_times || [])].filter(Boolean))].slice(0, 3);
  const raw = words === 'Repeats' ? [item.when_raw?.cron || item.when_raw?.schedule, item.timezone].filter(Boolean).join(' ') : '';
  const status = SCHED_ENDED.includes(item.status) || item.status === 'paused' || item.kind.startsWith('task_');
  const taskWords = task => {
    const closed = ['done', 'cancelled', 'archived'].includes(task.status) ? `, ${task.status}` : '';
    return task.title ? `${task.title} (${task.id}${closed})` : task.id;
  };
  return [
    ['Kind', SCHED_KIND_LABEL[item.kind] || item.kind],
    ['Repeats', scheduledRepeats(item) ? raw || words : ''],
    ['Next', item.status === 'paused' ? '' : next.map(at => scheduledFormatInstantWords(at, zoneName)).join(' · ')],
    ['Last run', scheduledFormatLastWords(item, zoneName, now).replace(/^last (?=\S)/, '')],
    ['Status', status ? [item.status, item.status_reason].filter(Boolean).join(', ') : ''],
    ['For', scheduledWhoHtml.names(item.who)],
    ['Tasks', (item.when_raw?.tasks || []).map(taskWords).join(' · ')],
    ['Project', item.project?.name ? `${item.project.name}${item.project.archived ? ' (archived)' : ''}` : ''],
    ['Created by', item.created_by && item.created_by !== 'unknown' ? item.created_by : ''],
    ['Approved by', item.approved_by || ''],
  ];
}
function scheduledOutcomeWords(outcome) {
  const text = String(outcome || '').replace(/_/g, ' ');
  return /^claimed \((.+)\)$/.exec(text)?.[1] || text;
}

function scheduledRowHtml({key, attrs = '', lead = '', title, note = '', problem = '', who, text = '', details = [], lines = [], open = null}) {
  const e = scheduledSafeEsc;
  const pairs = details.filter(([, value]) => value).map(([label, value]) => `<dt>${e(label)}</dt><dd>${e(value)}</dd>`).join('');
  return `<details class="sched-item" data-key="${e(key)}"${attrs}>
    <summary class="sched-row">
      <span class="sched-lead">${e(lead)}</span>
      <span class="sched-title">${e(title)}</span>
      ${problem ? `<span class="sched-problem">${e(problem)}</span>` : ''}
      ${note ? `<span class="sched-note">${e(note)}</span>` : ''}
      ${scheduledWhoHtml(who)}
    </summary>
    <div class="sched-detail">
      ${text ? `<p>${e(text)}</p>` : ''}
      ${lines.length ? `<ul>${lines.map(line => `<li>${e(line)}</li>`).join('')}</ul>` : ''}
      ${pairs ? `<dl>${pairs}</dl>` : ''}
      ${open ? `<button type="button" class="btn-line btn-sm" data-sched-open="${e(open.kind)}" data-open-id="${e(open.id)}" data-open-project="${e(open.project)}">${e({signoff: 'Open the Signoff', task: 'Open task', reminder: 'Open reminder'}[open.kind])}</button>` : ''}
    </div>
  </details>`;
}
function scheduledOpens(item, id) {
  const kind = item.kind === 'send' ? 'signoff' : item.kind.startsWith('task_') ? 'task' : item.kind === 'reminder' ? 'reminder' : '';
  return kind && id ? {kind, id, project: item.project?.slug || ''} : null;
}
async function scheduledOpen(kind, id, slug, title) {
  if (kind === 'signoff') return sgAttentionNavigate(null, id);
  const project = slug ? (state.projects || []).find(entry => entry.slug === slug) : null;
  if (slug && !project) throw new Error('Its project is archived or not available to you.');
  if (kind === 'task') return taskOpenReference({id, project_id: project ? project.id ?? project.project_id : null, project_slug: slug || null, label: title});
  const read = coreData(await post(remPath(null, 'schedules_get', slug || null), {schedule_id: id, ...(slug ? {} : {scope: 'global'})}));
  const reminder = remFromResult(read);
  if (!reminder) throw new Error('This reminder is no longer there.');
  return remindersOpenDetail(reminder, {project: slug || null});
}

function scheduledSectionRows(items, renderOne, zoneName, timeOf) {
  const groups = new Map();
  for (const item of items) {
    const key = SCHED_COLLAPSE_LABEL[item.collapse_group] ? item.collapse_group : groups.size;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(item);
  }
  return [...groups.values()].map(group => {
    const [first] = group;
    const label = SCHED_COLLAPSE_LABEL[first.collapse_group]?.(group.length, scheduledTitle(first));
    if (group.length === 1) return renderOne(first, label);
    const who = [...new Map(group.flatMap(i => i.who || []).filter(w => w?.name).map(w => [w.id || w.name, w])).values()];
    return scheduledRowHtml({
      key: `group:${first.collapse_group}`, attrs: ` data-collapse-group="${scheduledSafeEsc(first.collapse_group)}"`,
      lead: timeOf(first), title: label, who,
      lines: group.map(i => [timeOf(i) || scheduledWhenWords(i, zoneName), scheduledWhoHtml.names(i.who),
        first.collapse_group === 'calendar_alert' ? i.name : ''].filter(Boolean).join(' · ')),
    });
  }).join('');
}
function scheduledItemRow(item, zoneName, now, {lead = '', full = false, label = ''} = {}) {
  const e = scheduledSafeEsc;
  let cadence = full ? scheduledWhenWords(item, zoneName) : scheduledCadence(item, zoneName);
  if (full && cadence === 'Repeats' && scheduledNextAt(item)) cadence = `Next ${scheduledFormatInstantWords(scheduledNextAt(item), zoneName)}`;
  const paused = item.status === 'paused', reason = String(item.status_reason || '');
  return scheduledRowHtml({
    key: `${item.kind}:${item.id}`, attrs: ` data-kind="${e(item.kind)}" data-id="${e(item.id)}"`,
    lead, title: label || scheduledTitle(item), who: item.who,
    note: paused ? reason.charAt(0).toUpperCase() + reason.slice(1) || cadence : [item.project?.name, cadence].filter(Boolean).join(' · '),
    problem: paused ? '' : {failed: 'last run failed', claim_failed: 'last run failed', skipped_invalid: 'last run skipped',
      abandoned: 'last run abandoned'}[String(item.last_firing?.outcome || '')] || '',
    text: item.text === item.name ? '' : item.text || '', details: scheduledItemDetails(item, zoneName, now),
    open: scheduledOpens(item, item.id),
  });
}
function scheduledSectionHtml(id, label, body, plain = false) {
  const e = scheduledSafeEsc;
  return `<section class="tsec sched-sec${plain ? ' sched-plain' : ''}" data-section="${e(id)}">
    ${label ? `<div class="tsh"><h2>${e(label)}</h2></div>` : ''}
    <div class="tsi sched-list">${body}</div>
  </section>`;
}
function scheduledLiveItems(data, filters) {
  const seen = new Map();
  for (const id of ['due_now', 'upcoming', 'later', 'recurring', 'system', 'due_dates']) {
    const group = data?.groups?.[id];
    for (const item of Array.isArray(group) ? group : []) {
      const key = `${item?.kind}:${item?.id}`;
      if (!seen.has(key) && scheduledFilterMatches(item, filters) && !SCHED_ENDED.includes(item.status)) seen.set(key, item);
    }
  }
  return [...seen.values()];
}

function scheduledRenderUpcoming(data, filters, now) {
  const tz = scheduledOperationalZone(data), today = scheduledDayKey(now, tz), items = scheduledLiveItems(data, filters);
  const dueAt = item => item.when_raw?.due_at || item.last_firing?.at || item.when_raw?.at || '';
  const clock = at => scheduledIsDate(at) ? 'Due' : scheduledZoneParts(at, tz)?.exactTime || '';
  const date = at => {
    if (!at) return '';
    const day = scheduledDayKey(at, tz);
    return day === today ? clock(at) : scheduledFormatDateOnly(day);
  };
  const section = (id, label, rows, timeOf, plain) => rows.length ? scheduledSectionHtml(id, label, scheduledSectionRows(rows,
    (item, title) => scheduledItemRow(item, tz, now, {lead: timeOf(item), label: title}), tz, timeOf), plain) : '';
  const waiting = items.filter(item => item.status !== 'due' && item.status !== 'paused' && scheduledNextAt(item))
    .map(item => ({item, at: scheduledNextAt(item), day: scheduledDayKey(scheduledNextAt(item), tz)}))
    .sort((x, y) => x.day.localeCompare(y.day) || scheduledIsDate(y.at) - scheduledIsDate(x.at) || Date.parse(x.at) - Date.parse(y.at));
  const weekEnd = scheduledAddDays(today, 7), days = new Map();
  for (const {item, day} of waiting) {
    const id = day < weekEnd ? day : 'later';
    if (!days.has(id)) days.set(id, []);
    days.get(id).push(item);
  }
  const due = items.filter(item => item.status === 'due').sort((x, y) => String(dueAt(x)).localeCompare(String(dueAt(y))));
  return section('due_now', 'Due now', due, item => date(dueAt(item)))
    + [...days].map(([id, rows]) => id === 'later' ? section(id, 'Later', rows, item => date(scheduledNextAt(item)))
      : section(id, scheduledDayLabel(id, today), rows, item => clock(scheduledNextAt(item)))).join('')
    + section('paused', 'Paused', items.filter(item => item.status === 'paused' && !scheduledRepeats(item)), () => '', true);
}
function scheduledRenderRepeating(data, filters, now) {
  const tz = scheduledOperationalZone(data);
  const items = scheduledLiveItems(data, filters).filter(scheduledRepeats)
    .sort((x, y) => scheduledTitle(x).localeCompare(scheduledTitle(y), 'en', {sensitivity: 'base'}));
  const section = (id, label, paused) => {
    const rows = items.filter(item => (item.status === 'paused') === paused);
    return rows.length ? scheduledSectionHtml(id, label, scheduledSectionRows(rows,
      (item, title) => scheduledItemRow(item, tz, now, {full: true, label: title}), tz, () => ''), true) : '';
  };
  return section('repeating', '', false) + section('paused', 'Paused', true);
}
function scheduledRenderHistory(data, filters, now) {
  const e = scheduledSafeEsc, tz = scheduledOperationalZone(data), today = scheduledDayKey(now, tz);
  const log = data?.groups?.history || [], logged = new Set(log.map(entry => entry.schedule_id));
  const ended = (data?.groups?.ended || []).filter(item => scheduledFilterMatches(item, filters) && item.ended_at && !logged.has(item.id))
    .map(item => ({...item, fired_at: item.ended_at, outcome: item.status, summary: item.status_reason}));
  const days = new Map(), seen = new Set();
  for (const entry of [...log.filter(entry => scheduledFilterMatches(entry, filters)), ...ended]
    .sort((x, y) => Date.parse(y.fired_at) - Date.parse(x.fired_at))) {
    const key = `${entry.kind}:${entry.id}`;
    if (seen.has(key)) continue;
    seen.add(key);
    const day = scheduledDayKey(entry.fired_at, tz);
    if (!days.has(day)) days.set(day, []);
    days.get(day).push(entry);
  }
  const timeOf = entry => scheduledZoneParts(entry.fired_at, tz)?.exactTime || '';
  const row = (entry, label) => {
    const outcome = scheduledOutcomeWords(entry.outcome), failed = /failed/.test(outcome);
    const quiet = ['done', 'succeeded', 'filed', 'published', 'sent', 'delivered', 'dismissed', 'snoozed', 'woken', 'ended', 'claimed'].includes(outcome);
    return scheduledRowHtml({
      key: `history:${entry.id}`, attrs: ` data-kind="${e(entry.kind)}" data-history-id="${e(entry.id)}"`,
      lead: timeOf(entry), title: label || scheduledTitle(entry), who: entry.who,
      note: [entry.project?.name, quiet || failed ? '' : outcome].filter(Boolean).join(' · '), problem: failed ? outcome : '',
      details: [
        ['Kind', SCHED_KIND_LABEL[entry.kind] || entry.kind],
        ['When', scheduledFormatInstantWords(entry.fired_at, tz)],
        ['Result', [outcome, scheduledSummary(entry.summary)].filter(Boolean).join(', ')],
        ['Cost', scheduledFormatLastWords.cost(entry.cost_usd)],
        ['For', scheduledWhoHtml.names(entry.who)],
        ['Project', entry.project?.name || ''],
      ],
      open: scheduledOpens(entry, entry.kind === 'send' ? '' : entry.schedule_id || (entry.ended_at ? entry.id : '')),
    });
  };
  return [...days].map(([day, rows]) => scheduledSectionHtml(day, scheduledDayLabel(day, today), scheduledSectionRows(rows, row, tz, timeOf))).join('');
}
function scheduledRenderSections(data, {view = 'upcoming', filters = {}, now = Date.now()} = {}) {
  const render = {upcoming: scheduledRenderUpcoming, repeating: scheduledRenderRepeating, history: scheduledRenderHistory}[view];
  const empty = filters.agent ? 'Nothing here for this agent.' : SCHED_VIEWS.find(v => v.id === view)?.empty;
  return render(data, filters, now) || `<div class="state-block" data-kind="empty"><p>${scheduledSafeEsc(empty)}</p></div>`;
}
function scheduledRenderShell(data, shell) {
  const e = scheduledSafeEsc;
  const agents = data?.facets?.agents || [];
  const tabs = SCHED_VIEWS.map(v => `<button type="button" data-sched-view="${e(v.id)}" aria-pressed="${shell.view === v.id}">${e(v.label)}</button>`).join('');
  const options = agents.map(a => `<option value="${e(a.id)}"${shell.filters.agent === a.id ? ' selected' : ''}>${e(a.name)}</option>`).join('');
  return `<section class="sched" aria-label="Scheduled">
    <header class="sched-head">
      <div class="seg" role="group" aria-label="Scheduled views">${tabs}</div>
      ${agents.length > 1 ? `<select class="picker" data-sched-filter="agent" aria-label="Filter by agent"><option value="">All agents</option>${options}</select>` : ''}
    </header>
    ${data && shell.error ? `<p class="sched-stale" role="alert">Could not refresh. <button type="button" class="btn-line btn-sm" data-sched-retry>Retry</button></p>` : ''}
    <div class="sched-body">${data ? scheduledRenderSections(data, shell) : '<div class="state-block" data-kind="loading" role="status"><p>Loading…</p></div>'}</div>
  </section>`;
}

function scheduledMount(p) {
  if (!agentPaneViewAllowed(p.workspaceRole, 'scheduled')) return;
  const host = $('#agpad-body', p.el);
  if (!host) return;
  host.classList.add('sched-host');
  const saved = p.scheduledState || {};
  const s = {view: saved.view || 'upcoming', filters: {agent: saved.filters?.agent || ''}, data: saved.data || null,
    error: null, closed: false, lastLoad: 0, loading: false};
  p.scheduledMount = s;
  p.workspaceDispose = () => {
    s.closed = true;
    p.scheduledState = {view: s.view, filters: {...s.filters}, data: s.data};
    p.scheduledMount = null;
    host.classList.remove('sched-host');
  };
  function retry(button) {
    button.disabled = true;
    void load().then(() => { if (button.isConnected) button.disabled = false; });
  }
  const rowKey = row => `${row.closest('.sched-sec').dataset.section} ${row.dataset.key}`;
  const each = (selector, handle) => host.querySelectorAll(selector).forEach(handle);
  function paint() {
    if (s.closed || !host.isConnected) return;
    if (s.error && !s.data) return host.replaceChildren(stateBlock('failed', s.error, {label: 'Retry', run: retry}));
    const shown = `${s.view}:${s.filters.agent}`, same = s.shown === shown;
    const scroll = same ? host.querySelector('.sched-body')?.scrollTop || 0 : 0;
    const open = same ? [...host.querySelectorAll('.sched-item[open]')].map(rowKey) : [];
    s.shown = shown;
    host.innerHTML = scheduledRenderShell(s.data, s);
    if (open.length) each('.sched-item', row => { row.open = open.includes(rowKey(row)); });
    host.querySelector('.sched-body').scrollTop = scroll;
    each('[data-sched-view]', button => {
      button.onclick = () => {
        s.view = button.dataset.schedView || 'upcoming';
        paint();
      };
    });
    each('[data-sched-open]', button => {
      button.onclick = async () => {
        button.disabled = true;
        const {schedOpen, openId, openProject} = button.dataset;
        try { await scheduledOpen(schedOpen, openId, openProject, button.closest('.sched-item').querySelector('.sched-title').textContent); }
        catch (error) { say(error.code ? uiFailure(error, {load: true}) : error.message, {at: button, error: true}); }
        button.disabled = false;
      };
    });
    const again = host.querySelector('[data-sched-retry]');
    if (again) again.onclick = () => retry(again);
    each('[data-sched-filter]', select => {
      select.onchange = () => {
        s.filters[select.dataset.schedFilter] = select.value || '';
        paint();
      };
    });
  }
  async function load() {
    if (s.closed || s.loading) return;
    s.loading = true;
    s.lastLoad = Date.now();
    try {
      if (typeof loadGlobalAgentProfiles === 'function' && Array.isArray(globalAgentProfiles) && !globalAgentProfiles.length) {
        void loadGlobalAgentProfiles().then(() => paint()).catch(() => {});
      }
      const data = coreData(await api('/root/scheduled'));
      if (s.closed) return;
      if (data?.operational_timezone && typeof sjConfigure === 'function') sjConfigure(data.operational_timezone);
      s.data = data;
      s.error = null;
      paint();
    } catch (error) {
      if (s.closed) return;
      s.error = uiFailure(error, {load: true});
      paint();
    } finally {
      s.loading = false;
    }
  }
  s.load = load;
  paint();
  void load();
}
function scheduledTick(p) {
  const s = p?.scheduledMount;
  if (!s || s.closed || p.view !== 'scheduled') return;
  if (Date.now() - s.lastLoad >= 30000) void s.load();
}
