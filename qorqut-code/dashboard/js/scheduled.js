// The read-only Scheduled tab: what will happen next, what repeats, and what already ran, across session schedules, broadcasts,
// reminders, routines, approved messages with a send time, task snoozes, task due dates and system timers. One line per item, grouped
// by day; opening a row shows the rest and, for a task, a reminder or a message, a button that opens it. Nothing is changed from here:
// a message is sent now or cancelled in its Signoff, a reminder is snoozed or dismissed in its own view.
const SCHED_ENDPOINT = '/root/scheduled';
const SCHED_POLL_MS = 30000;

T_VIEW_LABEL.scheduled = 'Scheduled';
T_VIEW_ICON.scheduled = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>';

const SCHED_VIEWS = [
  { id: 'upcoming', label: 'Upcoming', empty: 'Nothing scheduled.' },
  { id: 'repeating', label: 'Repeating', empty: 'Nothing repeats.' },
  { id: 'history', label: 'History', empty: 'Nothing has run yet.' },
];

const SCHED_KIND_LABEL = {
  session: 'Session',
  broadcast: 'Broadcast',
  reminder: 'Reminder',
  routine: 'Routine',
  send: 'Message',
  task_snooze: 'Snoozed task',
  task_due: 'Task due date',
  system: 'System',
};

const SCHED_OPEN_LABEL = { signoff: 'Open the Signoff', task: 'Open task', reminder: 'Open reminder' };

const SCHED_COLLAPSE_LABEL = {
  browser_cleanup: count => count === 1 ? 'Daily tab cleanup' : `${count} daily tab cleanups`,
  calendar_alert: (count, only) => count === 1 ? only : `${count} calendar alerts`,
};

const SCHED_ENDED = ['ended', 'cancelled', 'dismissed', 'retired'];
// Outcomes that need no word on the row: it ran, or it was dealt with.
const SCHED_QUIET_OUTCOMES = ['done', 'succeeded', 'filed', 'published', 'sent', 'delivered', 'dismissed', 'snoozed', 'woken', 'ended', 'claimed'];
const SCHED_DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

function scheduledSafeEsc(value) {
  if (typeof esc === 'function') return esc(value);
  return String(value ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function scheduledOperationalZone(data) {
  return data?.operational_timezone || (typeof SJ_ZONE === 'string' && SJ_ZONE) || 'UTC';
}

function scheduledZoneParts(value, zoneName) {
  const d = value instanceof Date ? value : new Date(value);
  if (!Number.isFinite(d.getTime())) return null;
  const fmt = tz => new Intl.DateTimeFormat('en-US', {
    timeZone: tz,
    year: 'numeric',
    month: 'numeric',
    day: 'numeric',
    weekday: 'short',
    hour: 'numeric',
    minute: '2-digit',
    hour12: true,
  });
  let parts;
  try {
    parts = Object.fromEntries(fmt(zoneName || 'UTC').formatToParts(d).map(p => [p.type, p.value]));
  } catch (_) {
    parts = Object.fromEntries(fmt('UTC').formatToParts(d).map(p => [p.type, p.value]));
  }
  const monthNames = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const y = Number(parts.year), m = Number(parts.month), day = Number(parts.day);
  const dateKey = `${String(y).padStart(4, '0')}-${String(m).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
  const min = parts.minute || '00';
  const period = (parts.dayPeriod || '').toUpperCase();
  const shortTime = min === '00' ? `${parts.hour} ${period}`.trim() : `${parts.hour}:${min} ${period}`.trim();
  const exactTime = `${parts.hour}:${min} ${period}`.trim();
  return { dateKey, monthLabel: `${monthNames[m - 1] || parts.month} ${day}`, weekday: parts.weekday, shortTime, exactTime };
}

function scheduledAddDays(dateKey, days) {
  const d = new Date(`${dateKey}T12:00:00Z`);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

function scheduledFormatClock12(hour24, minute) {
  const h = Number(hour24), m = Number(minute);
  if (!Number.isInteger(h) || !Number.isInteger(m) || h < 0 || h > 23 || m < 0 || m > 59) return null;
  const period = h >= 12 ? 'PM' : 'AM';
  const h12 = h % 12 || 12;
  return m === 0 ? `${h12} ${period}` : `${h12}:${String(m).padStart(2, '0')} ${period}`;
}

function scheduledFormatDateOnly(dateStr) {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(dateStr || ''));
  if (!match) return String(dateStr || '');
  const d = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]), 12, 0, 0));
  return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' });
}

// Minutes a zone is ahead of UTC at one instant.
function scheduledZoneOffset(ms, zoneName) {
  try {
    const parts = Object.fromEntries(new Intl.DateTimeFormat('en-US', {
      timeZone: zoneName, hourCycle: 'h23', year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: 'numeric',
    }).formatToParts(new Date(ms)).map(p => [p.type, Number(p.value)]));
    return Math.round((Date.UTC(parts.year, parts.month - 1, parts.day, parts.hour, parts.minute) - ms) / 60000);
  } catch (_) {
    return null;
  }
}

function scheduledJoinWords(list) {
  return list.length < 3 ? list.join(' and ') : `${list.slice(0, -1).join(', ')} and ${list[list.length - 1]}`;
}

// The repeat in plain words. The server words clock times in the schedule's own zone; every other time in this tab is in the
// owner's zone, so they are moved to it here.
function scheduledWhenWords(item, zoneName) {
  const text = String(item?.when_words || '').trim();
  if (!text) return '';
  if (/^Wakes up at scheduled time$/i.test(text)) return '';
  const dueMatch = /^Due\s+(\d{4}-\d{2}-\d{2})$/.exec(text);
  if (dueMatch) return `Due ${scheduledFormatDateOnly(dueMatch[1])}`;

  let shift = 0;
  if (item.timezone && zoneName && item.timezone !== zoneName) {
    const at = Number.isFinite(Date.parse(item.next_at)) ? Date.parse(item.next_at) : Date.now();
    const from = scheduledZoneOffset(at, item.timezone), to = scheduledZoneOffset(at, zoneName);
    if (from == null || to == null) return `${text} (${item.timezone})`;
    shift = to - from;
  }
  const move = clock => {
    const [h, m] = clock.split(':').map(Number);
    const total = h * 60 + m + shift;
    return { day: Math.floor(total / 1440), minutes: ((total % 1440) + 1440) % 1440 };
  };
  const words = minutes => scheduledFormatClock12(Math.floor(minutes / 60), minutes % 60);

  const stepped = /^Cron (\d+) (\d+)-(\d+)\/(\d+) \* \* \*$/.exec(text);
  if (stepped) return `Every ${stepped[4]} hours, ${words(move(`${stepped[2]}:${stepped[1]}`).minutes)} to ${words(move(`${stepped[3]}:${stepped[1]}`).minutes)}`;
  if (/^Cron\s+/i.test(text)) return 'Repeats';
  const range = /^Daily every hour (\d{1,2}:\d{2})–(\d{1,2}:\d{2})$/.exec(text);
  if (range) return `Hourly, ${words(move(range[1]).minutes)} to ${words(move(range[2]).minutes)}`;
  const fixed = /^(.+) at (\d{1,2}:\d{2}(?:, \d{1,2}:\d{2})*)$/.exec(text);
  if (!fixed) return text;
  const moved = fixed[2].split(', ').map(move);
  const times = scheduledJoinWords(moved.map(t => t.minutes).sort((x, y) => x - y).map(words));
  if (fixed[1] === 'Daily') return `Daily at ${times}`;
  const days = fixed[1].split(', ').map(day => SCHED_DAYS.indexOf(day));
  // Times that land on different days have no short wording in the owner's zone.
  if (days.includes(-1) || moved.some(t => t.day !== moved[0].day)) return `${text} (${item.timezone})`;
  return `${days.map(day => SCHED_DAYS[(day + moved[0].day + 7) % 7]).join(', ')} at ${times}`;
}

// The repeat without its clock time, for a row that already shows the time.
function scheduledCadence(item, zoneName) {
  if (!scheduledRepeats(item)) return '';
  const words = scheduledWhenWords(item, zoneName);
  const [, lead, times] = /^(.+?) at (.+)$/.exec(words) || [];
  if (!lead || times.startsWith(':')) return words;
  const count = times.split(/, | and /).length;
  if (lead === 'Daily') return count > 1 ? `${count} times a day` : 'Daily';
  return lead.includes(',') ? lead : 'Weekly';
}

function scheduledRepeats(item) {
  return ['cron', 'interval'].includes(item?.when_raw?.kind);
}

function scheduledFormatInstantWords(value, zoneName) {
  if (!value) return '';
  if (/^\d{4}-\d{2}-\d{2}$/.test(String(value))) return scheduledFormatDateOnly(value);
  const parts = scheduledZoneParts(value, zoneName);
  if (!parts) return '';
  return `${parts.monthLabel}, ${parts.exactTime}`;
}

// A snoozed task's wake carries only its internal counter.
function scheduledSummary(summary) {
  const text = String(summary || '').trim();
  return /^Generation \d+$/.test(text) ? '' : text;
}

function scheduledFormatLastWords(item, zoneName, now = Date.now()) {
  const last = item?.last_firing;
  if (!last || typeof last !== 'object') return '';
  const kind = item.kind;
  const outcome = String(last.outcome || '').trim();
  const isDelivery = kind === 'reminder' || kind === 'broadcast';
  let verb = '';
  if (outcome === 'failed' || outcome === 'claim_failed') verb = 'last failed';
  else if (outcome.startsWith('skipped')) verb = 'last skipped';
  else if (outcome === 'running') verb = 'running';
  else if (isDelivery && ['published', 'sent', 'delivered', 'pending', 'dismissed', 'snoozed', 'mixed'].includes(outcome)) verb = 'last sent';
  else if (['done', 'succeeded', 'filed'].includes(outcome)) verb = 'last ran';
  else if (outcome) verb = `last ${outcome.replace(/_/g, ' ')}`;
  else verb = 'last ran';

  const parts = last.at ? scheduledZoneParts(last.at, zoneName) : null;
  const nowParts = scheduledZoneParts(now, zoneName);
  let whenText = '';
  if (parts && nowParts) {
    if (parts.dateKey === nowParts.dateKey) whenText = parts.shortTime;
    else if (parts.dateKey === scheduledAddDays(nowParts.dateKey, -1)) whenText = `yesterday ${parts.shortTime}`;
    else whenText = `${parts.monthLabel}, ${parts.shortTime}`;
  }

  let channel = '';
  let detail = '';
  const rawSummary = scheduledSummary(last.summary);
  if (rawSummary) {
    const viaMatch = /^via\s+(.+)$/i.exec(rawSummary);
    if (viaMatch) {
      const name = viaMatch[1].trim();
      channel = `via ${name.charAt(0).toUpperCase()}${name.slice(1)}`;
    } else if (rawSummary !== item.status_reason) {
      detail = rawSummary.slice(0, 80);
    }
  }
  const cost = typeof last.cost_usd === 'number' ? `$${last.cost_usd.toFixed(4)}` : '';
  const lead = [verb, whenText, channel].filter(Boolean).join(' ').replace(/\s+/g, ' ').trim();
  return [lead, detail, cost].filter(Boolean).join(' · ');
}

function scheduledAvatarHtml(actor) {
  const name = actor?.name || 'Unknown';
  if (typeof identityAvatar !== 'function') return '';
  let avatarKind = 'unknown';
  let meta = { ...actor };
  if (actor?.kind === 'human') {
    avatarKind = 'founder';
  } else if (actor?.kind === 'agent' || actor?.kind === 'agent_type') {
    avatarKind = 'agent';
    const profile = typeof globalAgentProfile === 'function' ? globalAgentProfile(actor.id) : null;
    const roleHint = actor.kind === 'agent_type' ? name.toLowerCase() : undefined;
    meta = { ...(roleHint ? { role_id: roleHint } : null), ...meta, ...(profile || null), ...(actor.id ? { agent_id: actor.id } : null) };
  } else if (actor?.kind === 'system') {
    avatarKind = 'agent';
    const lower = name.toLowerCase();
    const roleHint = lower.includes('learning') ? 'learning-applier' : lower.includes('watcher') ? 'watcher' : undefined;
    meta = { ...(roleHint ? { role_id: roleHint } : { icon: 'cpu' }), ...meta };
  }
  return identityAvatar(avatarKind, name, meta, name, false);
}

function scheduledWhoHtml(whoList) {
  const e = scheduledSafeEsc;
  const list = (Array.isArray(whoList) ? whoList : []).filter(w => w && w.name);
  if (!list.length) return '<span class="sched-who"></span>';
  const names = list.map(w => w.name).join(', ');
  return `<span class="sched-who" title="${e(names)}">${scheduledAvatarHtml(list[0])}<span class="sched-who-name">${e(list[0].name)}</span>${list.length > 1 ? `<span class="sched-who-more">+${list.length - 1}</span>` : ''}</span>`;
}

function scheduledFilterMatches(item, filters) {
  if (!item || typeof item !== 'object') return false;
  if (!filters?.agent) return true;
  return (Array.isArray(item.who) ? item.who : []).some(w => w && w.id === filters.agent);
}

function scheduledNextAt(item) {
  return item.next_at || (Array.isArray(item.next_times) && item.next_times[0]) || null;
}

function scheduledIsDate(value) {
  return /^\d{4}-\d{2}-\d{2}$/.test(String(value || ''));
}

function scheduledDayKey(value, zoneName) {
  return scheduledIsDate(value) ? value : scheduledZoneParts(value, zoneName)?.dateKey || '';
}

function scheduledDayLabel(dayKey, todayKey) {
  if (dayKey === todayKey) return 'Today';
  if (dayKey === scheduledAddDays(todayKey, 1)) return 'Tomorrow';
  if (dayKey === scheduledAddDays(todayKey, -1)) return 'Yesterday';
  const weekday = SCHED_DAYS[new Date(`${dayKey}T12:00:00Z`).getUTCDay()];
  return `${weekday}, ${scheduledFormatDateOnly(dayKey)}`;
}

// "Watcher: periodic watch" next to the agent Watcher reads "Periodic watch".
function scheduledTitle(item) {
  const name = String(item.name || item.text || item.id || '');
  const lead = `${item.who?.[0]?.name || ''}: `;
  if (lead.length < 3 || !name.startsWith(lead) || name.length === lead.length) return name;
  const rest = name.slice(lead.length);
  return rest.charAt(0).toUpperCase() + rest.slice(1);
}

function scheduledLastProblem(item) {
  const outcome = String(item.last_firing?.outcome || '');
  if (outcome === 'failed' || outcome === 'claim_failed') return 'last run failed';
  if (outcome === 'skipped_invalid') return 'last run skipped';
  return outcome === 'abandoned' ? 'last run abandoned' : '';
}

// A linked Task: its title and id, and that it is closed.
function scheduledTaskWords(task) {
  const closed = ['done', 'cancelled', 'archived'].includes(task.status) ? `, ${task.status}` : '';
  return task.title ? `${task.title} (${task.id}${closed})` : task.id;
}

// What one opened row says, as label and value pairs. Everything the row itself leaves out is here.
function scheduledItemDetails(item, zoneName, now) {
  const words = scheduledWhenWords(item, zoneName);
  const next = [...new Set([scheduledNextAt(item), ...(item.next_times || [])].filter(Boolean))].slice(0, 3);
  const raw = words === 'Repeats' ? [item.when_raw?.cron || item.when_raw?.schedule, item.timezone].filter(Boolean).join(' ') : '';
  const status = SCHED_ENDED.includes(item.status) || item.status === 'paused' || item.kind.startsWith('task_');
  return [
    ['Kind', SCHED_KIND_LABEL[item.kind] || item.kind],
    ['Repeats', scheduledRepeats(item) ? raw || words : ''],
    ['Next', item.status === 'paused' ? '' : next.map(at => scheduledFormatInstantWords(at, zoneName)).join(' · ')],
    ['Last run', scheduledFormatLastWords(item, zoneName, now).replace(/^last (?=\S)/, '')],
    ['Status', status ? [item.status, item.status_reason].filter(Boolean).join(', ') : ''],
    ['For', (item.who || []).map(w => w?.name).filter(Boolean).join(', ')],
    ['Tasks', (item.when_raw?.tasks || []).map(scheduledTaskWords).join(' · ')],
    ['Project', item.project?.name ? `${item.project.name}${item.project.archived ? ' (archived)' : ''}` : ''],
    ['Created by', item.created_by && item.created_by !== 'unknown' ? item.created_by : ''],
    ['Approved by', item.approved_by || ''],
  ];
}

function scheduledHistoryDetails(entry, zoneName) {
  return [
    ['Kind', SCHED_KIND_LABEL[entry.kind] || entry.kind],
    ['When', scheduledFormatInstantWords(entry.fired_at, zoneName)],
    ['Result', [scheduledOutcomeWords(entry.outcome), scheduledSummary(entry.summary)].filter(Boolean).join(', ')],
    ['Cost', typeof entry.cost_usd === 'number' ? `$${entry.cost_usd.toFixed(4)}` : ''],
    ['For', (entry.who || []).map(w => w?.name).filter(Boolean).join(', ')],
    ['Project', entry.project?.name || ''],
  ];
}

// "claimed (running)" is the engine's wording for a session it started; the session's own state is the part that says something.
function scheduledOutcomeWords(outcome) {
  const text = String(outcome || '').replace(/_/g, ' ');
  return /^claimed \((.+)\)$/.exec(text)?.[1] || text;
}

// One row: when, what, one quiet note, who. Opened, it shows its whole title, `text` (the wording behind the title), `lines` and
// the `details` pairs.
function scheduledRowHtml({ key, attrs = '', lead = '', title, note = '', problem = '', who, text = '', details = [], lines = [], open = null }) {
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
      ${open ? `<button type="button" class="btn-line btn-sm" data-sched-open="${e(open.kind)}" data-open-id="${e(open.id)}" data-open-project="${e(open.project)}">${e(SCHED_OPEN_LABEL[open.kind])}</button>` : ''}
    </div>
  </details>`;
}

// The record behind a row, for the kinds that have one of their own; `id` is that record's.
function scheduledOpens(item, id) {
  const kind = item.kind === 'send' ? 'signoff' : item.kind.startsWith('task_') ? 'task' : item.kind === 'reminder' ? 'reminder' : '';
  return kind && id ? { kind, id, project: item.project?.slug || '' } : null;
}

async function scheduledOpen(kind, id, slug, title) {
  if (kind === 'signoff') return sgAttentionNavigate(null, id);
  const project = slug ? (state.projects || []).find(entry => entry.slug === slug) : null;
  if (slug && !project) throw new Error('Its project is archived or not available to you.');
  if (kind === 'task') return taskOpenReference({ id, project_id: project ? project.id ?? project.project_id : null, project_slug: slug || null, label: title });
  const read = coreData(await post(remPath(null, 'schedules_get', slug || null), { schedule_id: id, ...(slug ? {} : { scope: 'global' }) }));
  const reminder = remFromResult(read);
  if (!reminder) throw new Error('This reminder is no longer there.');
  return remindersOpenDetail(reminder, { project: slug || null });
}

// Browser cleanups and calendar alerts come in numbers: more than one in a section is one row that lists them when opened.
function scheduledSectionRows(items, renderOne, zoneName, timeOf) {
  const rows = [];
  const byTag = new Map();
  for (const item of items) {
    const tag = SCHED_COLLAPSE_LABEL[item.collapse_group] ? item.collapse_group : '';
    if (!tag) { rows.push([item]); continue; }
    if (byTag.has(tag)) { byTag.get(tag).push(item); continue; }
    const group = [item];
    byTag.set(tag, group);
    rows.push(group);
  }
  return rows.map(group => {
    const [first] = group;
    const label = SCHED_COLLAPSE_LABEL[first.collapse_group]?.(group.length, scheduledTitle(first));
    if (group.length === 1) return renderOne(first, label);
    const who = [...new Map(group.flatMap(i => i.who || []).filter(w => w?.name).map(w => [w.id || w.name, w])).values()];
    return scheduledRowHtml({
      key: `group:${first.collapse_group}`, attrs: ` data-collapse-group="${scheduledSafeEsc(first.collapse_group)}"`,
      lead: timeOf(first), title: label, who,
      lines: group.map(i => [timeOf(i) || scheduledWhenWords(i, zoneName), (i.who || []).map(w => w?.name).filter(Boolean).join(', '), first.collapse_group === 'calendar_alert' ? i.name : ''].filter(Boolean).join(' · ')),
    });
  }).join('');
}

function scheduledItemRow(item, zoneName, now, { lead = '', full = false, label = '' } = {}) {
  const e = scheduledSafeEsc;
  const title = label || scheduledTitle(item);
  let cadence = full ? scheduledWhenWords(item, zoneName) : scheduledCadence(item, zoneName);
  // A repeat with no short wording says when it is next instead.
  if (full && cadence === 'Repeats' && scheduledNextAt(item)) cadence = `Next ${scheduledFormatInstantWords(scheduledNextAt(item), zoneName)}`;
  const paused = item.status === 'paused';
  const reason = String(item.status_reason || '');
  return scheduledRowHtml({
    key: `${item.kind}:${item.id}`, attrs: ` data-kind="${e(item.kind)}" data-id="${e(item.id)}"`,
    lead, title, who: item.who,
    note: paused ? reason.charAt(0).toUpperCase() + reason.slice(1) || cadence : [item.project?.name, cadence].filter(Boolean).join(' · '),
    problem: paused ? '' : scheduledLastProblem(item),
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

// Every live item once: the server lists one under each group it belongs to.
function scheduledLiveItems(data, filters) {
  const groups = data?.groups || {};
  const seen = new Map();
  for (const id of ['due_now', 'upcoming', 'later', 'recurring', 'system', 'due_dates']) {
    for (const item of Array.isArray(groups[id]) ? groups[id] : []) {
      const key = `${item?.kind}:${item?.id}`;
      if (!seen.has(key) && scheduledFilterMatches(item, filters) && !SCHED_ENDED.includes(item.status)) seen.set(key, item);
    }
  }
  return [...seen.values()];
}

function scheduledRenderUpcoming(data, filters, now) {
  const tz = scheduledOperationalZone(data);
  const today = scheduledDayKey(now, tz);
  const items = scheduledLiveItems(data, filters);
  const dueAt = item => item.when_raw?.due_at || item.last_firing?.at || item.when_raw?.at || '';
  const due = items.filter(item => item.status === 'due').sort((x, y) => String(dueAt(x)).localeCompare(String(dueAt(y))));
  // Paused repeats have no next time to list; they are on Repeating.
  const paused = items.filter(item => item.status === 'paused' && !scheduledRepeats(item));
  const waiting = items.filter(item => item.status !== 'due' && item.status !== 'paused' && scheduledNextAt(item))
    .map(item => ({ item, at: scheduledNextAt(item), day: scheduledDayKey(scheduledNextAt(item), tz) }))
    // A due date has no clock time; it leads its day.
    .sort((x, y) => x.day.localeCompare(y.day) || scheduledIsDate(y.at) - scheduledIsDate(x.at) || Date.parse(x.at) - Date.parse(y.at));
  const clock = at => scheduledIsDate(at) ? 'Due' : scheduledZoneParts(at, tz)?.exactTime || '';
  const date = at => at ? (scheduledDayKey(at, tz) === today ? clock(at) : scheduledFormatDateOnly(scheduledDayKey(at, tz))) : '';

  const blocks = [];
  const add = (id, label, rows, timeOf, plain) => {
    if (rows.length) blocks.push(scheduledSectionHtml(id, label, scheduledSectionRows(rows, (item, title) => scheduledItemRow(item, tz, now, { lead: timeOf(item), label: title }), tz, timeOf), plain));
  };
  add('due_now', 'Due now', due, item => date(dueAt(item)));
  const weekEnd = scheduledAddDays(today, 7);
  const days = new Map();
  for (const entry of waiting) {
    const id = entry.day < weekEnd ? entry.day : 'later';
    if (!days.has(id)) days.set(id, []);
    days.get(id).push(entry.item);
  }
  for (const [id, rows] of days) {
    if (id === 'later') add(id, 'Later', rows, item => date(scheduledNextAt(item)));
    else add(id, scheduledDayLabel(id, today), rows, item => clock(scheduledNextAt(item)));
  }
  add('paused', 'Paused', paused, () => '', true);
  return blocks.join('');
}

function scheduledRenderRepeating(data, filters, now) {
  const tz = scheduledOperationalZone(data);
  const items = scheduledLiveItems(data, filters).filter(scheduledRepeats)
    .sort((x, y) => scheduledTitle(x).localeCompare(scheduledTitle(y), 'en', { sensitivity: 'base' }));
  const section = (id, label, rows) => rows.length
    ? scheduledSectionHtml(id, label, scheduledSectionRows(rows, (item, title) => scheduledItemRow(item, tz, now, { full: true, label: title }), tz, () => ''), true) : '';
  return section('repeating', '', items.filter(item => item.status !== 'paused')) + section('paused', 'Paused', items.filter(item => item.status === 'paused'));
}

function scheduledRenderHistory(data, filters, now) {
  const e = scheduledSafeEsc;
  const tz = scheduledOperationalZone(data);
  const today = scheduledDayKey(now, tz);
  const fired = (data?.groups?.history || []).filter(entry => scheduledFilterMatches(entry, filters));
  const known = new Set((data?.groups?.history || []).map(entry => entry.schedule_id));
  // A schedule that ended with nothing in the run log (cancelled before it fired, or older than the log) is listed on the day it ended.
  const ended = (data?.groups?.ended || []).filter(item => scheduledFilterMatches(item, filters) && item.ended_at && !known.has(item.id))
    .map(item => ({ ...item, fired_at: item.ended_at, outcome: item.status, summary: item.status_reason }));
  const days = new Map();
  const seen = new Set();
  for (const entry of [...fired, ...ended].sort((x, y) => Date.parse(y.fired_at) - Date.parse(x.fired_at))) {
    const key = `${entry.kind}:${entry.id}`;
    if (seen.has(key)) continue;
    seen.add(key);
    const day = scheduledDayKey(entry.fired_at, tz);
    if (!days.has(day)) days.set(day, []);
    days.get(day).push(entry);
  }
  const timeOf = entry => scheduledZoneParts(entry.fired_at, tz)?.exactTime || '';
  const row = (entry, label) => {
    const outcome = scheduledOutcomeWords(entry.outcome);
    const failed = /failed/.test(outcome);
    const quiet = SCHED_QUIET_OUTCOMES.includes(outcome);
    return scheduledRowHtml({
      key: `history:${entry.id}`, attrs: ` data-kind="${e(entry.kind)}" data-history-id="${e(entry.id)}"`,
      lead: timeOf(entry), title: label || scheduledTitle(entry), who: entry.who,
      note: [entry.project?.name, quiet || failed ? '' : outcome].filter(Boolean).join(' · '), problem: failed ? outcome : '',
      details: scheduledHistoryDetails(entry, tz), open: scheduledOpens(entry, entry.kind === 'send' ? '' : entry.schedule_id || (entry.ended_at ? entry.id : '')),
    });
  };
  return [...days].map(([day, rows]) => scheduledSectionHtml(day, scheduledDayLabel(day, today), scheduledSectionRows(rows, row, tz, timeOf))).join('');
}

function scheduledRenderSections(data, { view = 'upcoming', filters = {}, now = Date.now() } = {}) {
  const render = { upcoming: scheduledRenderUpcoming, repeating: scheduledRenderRepeating, history: scheduledRenderHistory }[view];
  const empty = filters.agent ? 'Nothing here for this agent.' : SCHED_VIEWS.find(v => v.id === view)?.empty;
  return render(data, filters, now) || `<div class="state-block" data-kind="empty"><p>${scheduledSafeEsc(empty)}</p></div>`;
}

function scheduledRenderShell(data, stateObj) {
  const e = scheduledSafeEsc;
  const agents = data?.facets?.agents || [];
  const viewTabs = SCHED_VIEWS.map(v =>
    `<button type="button" data-sched-view="${e(v.id)}" aria-pressed="${stateObj.view === v.id}">${e(v.label)}</button>`
  ).join('');
  const agentOpts = ['<option value="">All agents</option>',
    ...agents.map(a => `<option value="${e(a.id)}"${stateObj.filters.agent === a.id ? ' selected' : ''}>${e(a.name)}</option>`)].join('');
  return `<section class="sched" aria-label="Scheduled">
    <header class="sched-head">
      <div class="seg" role="group" aria-label="Scheduled views">${viewTabs}</div>
      ${agents.length > 1 ? `<select class="picker" data-sched-filter="agent" aria-label="Filter by agent">${agentOpts}</select>` : ''}
    </header>
    ${data && stateObj.error ? `<p class="sched-stale" role="alert">Could not refresh. <button type="button" class="btn-line btn-sm" data-sched-retry>Retry</button></p>` : ''}
    <div class="sched-body">${data ? scheduledRenderSections(data, stateObj) : '<div class="state-block" data-kind="loading" role="status"><p>Loading…</p></div>'}</div>
  </section>`;
}

function scheduledMount(p) {
  if (!agentPaneViewAllowed(p.workspaceRole, 'scheduled')) return;
  const host = $('#agpad-body', p.el);
  if (!host) return;
  host.classList.add('sched-host');
  const saved = p.scheduledState || {};
  const s = {
    view: saved.view || 'upcoming',
    filters: { agent: saved.filters?.agent || '' },
    data: saved.data || null,
    error: null,
    closed: false,
    lastLoad: 0,
    loading: false,
  };
  p.scheduledMount = s;
  p.workspaceDispose = () => {
    s.closed = true;
    p.scheduledState = { view: s.view, filters: { ...s.filters }, data: s.data };
    p.scheduledMount = null;
    host.classList.remove('sched-host');
  };

  // A pressed Retry waits for its answer; a failure puts the line and its button back.
  function retry(button) {
    button.disabled = true;
    void load().then(() => { if (button.isConnected) button.disabled = false; });
  }

  function paint() {
    if (s.closed || !host.isConnected) return;
    if (s.error && !s.data) {
      host.replaceChildren(stateBlock('failed', s.error, { label: 'Retry', run: retry }));
      return;
    }
    // The list repaints every half minute; the reader keeps their place and the rows they opened.
    const shown = `${s.view}:${s.filters.agent}`;
    const scroll = s.shown === shown ? host.querySelector('.sched-body')?.scrollTop || 0 : 0;
    const open = s.shown === shown ? [...host.querySelectorAll('.sched-item[open]')].map(row => `${row.closest('.sched-sec').dataset.section} ${row.dataset.key}`) : [];
    s.shown = shown;
    host.innerHTML = scheduledRenderShell(s.data, s);
    for (const row of open.length ? host.querySelectorAll('.sched-item') : []) row.open = open.includes(`${row.closest('.sched-sec').dataset.section} ${row.dataset.key}`);
    host.querySelector('.sched-body').scrollTop = scroll;
    host.querySelectorAll('[data-sched-view]').forEach(btn => {
      btn.onclick = () => {
        s.view = btn.dataset.schedView || 'upcoming';
        paint();
      };
    });
    host.querySelectorAll('[data-sched-open]').forEach(btn => {
      btn.onclick = async () => {
        btn.disabled = true;
        try { await scheduledOpen(btn.dataset.schedOpen, btn.dataset.openId, btn.dataset.openProject, btn.closest('.sched-item').querySelector('.sched-title').textContent); }
        catch (error) { say(error.code ? uiFailure(error, { load: true }) : error.message, { at: btn, error: true }); }
        btn.disabled = false;
      };
    });
    const again = host.querySelector('[data-sched-retry]');
    if (again) again.onclick = () => retry(again);
    host.querySelectorAll('[data-sched-filter]').forEach(sel => {
      sel.onchange = () => {
        s.filters[sel.dataset.schedFilter] = sel.value || '';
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
      const data = coreData(await api(SCHED_ENDPOINT));
      if (s.closed) return;
      if (data?.operational_timezone && typeof sjConfigure === 'function') sjConfigure(data.operational_timezone);
      s.data = data;
      s.error = null;
      paint();
    } catch (error) {
      if (s.closed) return;
      s.error = uiFailure(error, { load: true });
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
  if (Date.now() - s.lastLoad >= SCHED_POLL_MS) void s.load();
}
