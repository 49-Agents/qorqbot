// The read-only Scheduled tab: everything recurring and future across session schedules, broadcasts, reminders, routines,
// task snoozes, task due dates and system timers, plus recent firing history. No mutating controls and no links to editors.
const SCHED_ENDPOINT = '/root/scheduled';
const SCHED_POLL_MS = 30000;

T_VIEW_LABEL.scheduled = 'Scheduled';
T_VIEW_ICON.scheduled = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>';

const SCHED_VIEWS = [
  { id: 'all', label: 'All' },
  { id: 'due_now', label: 'Due now' },
  { id: 'upcoming', label: 'Upcoming (7d)' },
  { id: 'later', label: 'Later' },
  { id: 'recurring', label: 'Recurring' },
  { id: 'due_dates', label: 'Due dates' },
  { id: 'system', label: 'System' },
  { id: 'ended', label: 'Ended (30d)' },
  { id: 'history', label: 'History' },
];

const SCHED_KIND_LABEL = {
  session: 'Session',
  broadcast: 'Broadcast',
  reminder: 'Reminder',
  routine: 'Routine',
  task_snooze: 'Snoozed task',
  task_due: 'Due date',
  system: 'System',
};

const SCHED_KIND_PATHS = {
  session: 'M4 14a1 1 0 0 1-.78-1.63l9.9-10.2a.5.5 0 0 1 .86.46l-1.92 6.02A1 1 0 0 0 13 10h7a1 1 0 0 1 .78 1.63l-9.9 10.2a.5.5 0 0 1-.86-.46l1.92-6.02A1 1 0 0 0 11 14z',
  broadcast: 'm3 11 18-5v12L3 14v-3zM11.6 16.8a3 3 0 1 1-5.8-1.6',
  reminder: 'M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9ZM10 21h4',
  routine: 'M3 12a9 9 0 0 1 15.36-6.36L21 8M21 3v5h-5M21 12a9 9 0 0 1-15.36 6.36L3 16M8 16H3v5',
  task_snooze: 'M12 7v5l3 2',
  task_due: 'M16 3v4M8 3v4M3 11h18',
  system: 'M15 2v2M15 20v2M2 15h2M2 9h2M20 15h2M20 9h2M9 2v2M9 20v2',
};

const SCHED_COLLAPSE_LABEL = {
  browser_cleanup: count => `${count} daily tab cleanup${count === 1 ? '' : 's'}`,
  calendar_alert: count => `${count} calendar alert${count === 1 ? '' : 's'}`,
};

function scheduledSafeEsc(value) {
  if (typeof esc === 'function') return esc(value);
  return String(value ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function scheduledOperationalZone(data) {
  return data?.operational_timezone || (typeof SJ_ZONE === 'string' && SJ_ZONE) || 'UTC';
}

function scheduledKindIcon(kind) {
  const label = SCHED_KIND_LABEL[kind] || kind || 'Item';
  let inner;
  if (kind === 'task_snooze') {
    inner = `<circle cx="12" cy="12" r="9"/><path d="${SCHED_KIND_PATHS.task_snooze}"/>`;
  } else if (kind === 'task_due') {
    inner = `<rect x="3" y="5" width="18" height="16" rx="2"/><path d="${SCHED_KIND_PATHS.task_due}"/>`;
  } else if (kind === 'system') {
    inner = `<rect width="16" height="16" x="4" y="4" rx="2"/><rect width="6" height="6" x="9" y="9" rx="1"/><path d="${SCHED_KIND_PATHS.system}"/>`;
  } else {
    inner = `<path d="${SCHED_KIND_PATHS[kind] || SCHED_KIND_PATHS.reminder}"/>`;
  }
  return `<span class="sched-kind-icon" title="${scheduledSafeEsc(label)}" aria-label="${scheduledSafeEsc(label)}"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${inner}</svg></span>`;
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

function scheduledWhenWords(item) {
  let text = String(item?.when_words || '').trim();
  if (!text) return '';
  if (/^Cron\s+/i.test(text)) return 'Recurring';
  if (/^Wakes up at scheduled time$/i.test(text)) return 'Snoozed';
  const dueMatch = /^Due\s+(\d{4}-\d{2}-\d{2})$/.exec(text);
  if (dueMatch) return `Due ${scheduledFormatDateOnly(dueMatch[1])}`;
  text = text.replace(/(^|[\s,(–-])(\d{1,2}):(\d{2})\b/g, (whole, lead, h, m) => {
    const formatted = scheduledFormatClock12(h, m);
    return formatted ? `${lead}${formatted}` : whole;
  });
  text = text.replace(/\bat\s+((?:\d{1,2}(?::\d{2})?\s+[AP]M)(?:,\s*\d{1,2}(?::\d{2})?\s+[AP]M)+)$/, (_m, list) => {
    const items = list.split(/,\s*/);
    if (items.length === 2) return `at ${items[0]} and ${items[1]}`;
    return `at ${items.slice(0, -1).join(', ')}, and ${items[items.length - 1]}`;
  });
  return text;
}

function scheduledFormatInstantWords(value, zoneName) {
  if (!value) return '';
  if (/^\d{4}-\d{2}-\d{2}$/.test(String(value))) return scheduledFormatDateOnly(value);
  const parts = scheduledZoneParts(value, zoneName);
  if (!parts) return '';
  return `${parts.monthLabel}, ${parts.exactTime}`;
}

function scheduledFormatNextRelative(value, zoneName, now = Date.now()) {
  if (!value) return '';
  if (/^\d{4}-\d{2}-\d{2}$/.test(String(value))) {
    const today = scheduledZoneParts(now, zoneName)?.dateKey || new Date(now).toISOString().slice(0, 10);
    const diffDays = Math.round((Date.parse(`${value}T12:00:00Z`) - Date.parse(`${today}T12:00:00Z`)) / 86400000);
    if (diffDays === 0) return 'today';
    if (diffDays === 1) return 'tomorrow';
    if (diffDays === -1) return 'yesterday';
    if (diffDays > 1 && diffDays < 7) return `in ${diffDays} d`;
    if (diffDays < -1) return `${-diffDays} d ago`;
    return scheduledFormatDateOnly(value);
  }
  const ms = Date.parse(value);
  if (!Number.isFinite(ms)) return '';
  const diff = ms - now;
  const parts = scheduledZoneParts(ms, zoneName);
  const nowParts = scheduledZoneParts(now, zoneName);
  if (!parts || !nowParts) return '';
  if (diff <= 0 && diff > -60000) return 'now';
  if (diff > 0 && diff < 3600000) return `in ${Math.max(1, Math.round(diff / 60000))} min`;
  if (diff >= 3600000 && diff < 6 * 3600000) return `in ${Math.round(diff / 3600000)} h`;
  if (diff < 0) {
    const ago = -diff;
    if (ago < 3600000) return `${Math.max(1, Math.round(ago / 60000))} min ago`;
    if (ago < 12 * 3600000) return `${Math.round(ago / 3600000)} h ago`;
    if (parts.dateKey === nowParts.dateKey) return `today ${parts.exactTime}`;
    if (parts.dateKey === scheduledAddDays(nowParts.dateKey, -1)) return `yesterday ${parts.exactTime}`;
    return `${parts.monthLabel}, ${parts.shortTime}`;
  }
  if (parts.dateKey === nowParts.dateKey) return `today ${parts.exactTime}`;
  if (parts.dateKey === scheduledAddDays(nowParts.dateKey, 1)) return `tomorrow ${parts.exactTime}`;
  if (diff < 7 * 86400000) return `${parts.weekday} ${parts.shortTime}`;
  return `${parts.monthLabel}, ${parts.shortTime}`;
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
  const rawSummary = String(last.summary || '').trim();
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
  if (!list.length) return '';
  const items = list.map((w, i) => `<span class="sched-who-item">${scheduledAvatarHtml(w)}<span>${e(w.name)}${i < list.length - 1 ? ',' : ''}</span></span>`).join('');
  return `<span class="sched-who">${items}</span>`;
}

function scheduledFilterMatches(item, filters) {
  if (!item || typeof item !== 'object') return false;
  if (filters.kind && item.kind !== filters.kind) return false;
  if (filters.agent) {
    const who = Array.isArray(item.who) ? item.who : [];
    if (!who.some(w => w && w.id === filters.agent)) return false;
  }
  if (filters.project) {
    if (filters.project === 'global') {
      if (item.scope !== 'global' && item.project != null) return false;
    } else if ((item.project?.id || '') !== filters.project) {
      return false;
    }
  }
  return true;
}

// Collapse browser cleanups into one line ("N daily tab cleanups") and calendar alerts into one line ("N calendar alerts").
function scheduledGroupDisplayRows(items) {
  const rows = [];
  const collapsed = { browser_cleanup: [], calendar_alert: [] };
  for (const item of Array.isArray(items) ? items : []) {
    const tag = item?.collapse_group;
    if (tag === 'browser_cleanup' || tag === 'calendar_alert') {
      collapsed[tag].push(item);
    } else {
      rows.push({ collapsed: false, item });
    }
  }
  for (const tag of ['browser_cleanup', 'calendar_alert']) {
    if (collapsed[tag].length) {
      rows.push({ collapsed: true, tag, count: collapsed[tag].length, items: collapsed[tag] });
    }
  }
  return rows;
}

function scheduledRawLabel(item) {
  const raw = item?.when_raw;
  if (!raw || typeof raw !== 'object') return '';
  if (raw.cron) return raw.cron;
  if (raw.schedule) return raw.schedule;
  if (raw.kind === 'interval' && raw.every_seconds) return `every ${raw.every_seconds}s`;
  if (raw.kind === 'due_date' && raw.due) return raw.due;
  if (raw.at) return raw.at;
  if (raw.snoozed_until) return raw.snoozed_until;
  return '';
}

function scheduledRowTooltip(item, tz) {
  const bits = [];
  const raw = scheduledRawLabel(item);
  if (raw) bits.push(raw);
  if (item.timezone && item.timezone !== tz) bits.push(`Zone: ${item.timezone}`);
  const nextVal = item.next_at || (Array.isArray(item.next_times) && item.next_times[0]);
  if (nextVal) bits.push(`Next: ${scheduledFormatInstantWords(nextVal, tz) || nextVal}`);
  if (item.created_by) bits.push(`Created by ${item.created_by}`);
  if (item.approved_by) bits.push(`Approved by ${item.approved_by}`);
  return bits.join(' · ');
}

function scheduledRenderItemRow(item, tz, now = Date.now()) {
  const e = scheduledSafeEsc;
  const title = item.name || item.text || item.id;
  const whoHtml = scheduledWhoHtml(item.who);
  const projectText = item.project?.name ? `${item.project.name}${item.project.archived ? ' (archived)' : ''}` : '';
  const whenText = scheduledWhenWords(item);
  const lastText = scheduledFormatLastWords(item, tz, now);
  const metaParts = [whoHtml, projectText ? `<span>${e(projectText)}</span>` : '', whenText ? `<span>${e(whenText)}</span>` : '', lastText ? `<span>${e(lastText)}</span>` : ''].filter(Boolean);
  const metaHtml = metaParts.join('<span class="sched-sep" aria-hidden="true">·</span>');

  const nextVal = item.next_at || (Array.isArray(item.next_times) && item.next_times[0]) || null;
  const nextText = nextVal ? scheduledFormatNextRelative(nextVal, tz, now) : '';
  const nextTip = nextVal ? scheduledFormatInstantWords(nextVal, tz) : '';

  const cleanStatus = String(item.status || '').replace(/[^a-z0-9_-]/gi, '');
  const statusClass = `sched-status sched-status-${cleanStatus}`;
  const statusText = item.status_reason ? `${item.status} (${item.status_reason})` : (item.status || '');
  const tip = scheduledRowTooltip(item, tz);

  return `<div class="trow agwork-row sched-row" data-kind="${e(item.kind)}" data-id="${e(item.id)}"${tip ? ` title="${e(tip)}"` : ''}>
    ${scheduledKindIcon(item.kind)}
    <div class="agwork-main sched-main">
      <p class="ttl">${e(title)}</p>
      ${metaHtml ? `<small class="task-snooze-label agwork-line sched-line">${metaHtml}</small>` : ''}
    </div>
    ${(nextText || statusText) ? `<span class="agwork-tail sched-tail">
      ${nextText ? `<span class="sched-next"${nextTip ? ` title="${e(nextTip)}"` : ''}>${e(nextText)}</span>` : ''}
      ${statusText ? `<span class="${e(statusClass)}" title="${e(statusText)}">${e(statusText)}</span>` : ''}
    </span>` : ''}
  </div>`;
}

function scheduledRenderCollapsedRow(entry, tz, now = Date.now()) {
  const e = scheduledSafeEsc;
  const labelFn = SCHED_COLLAPSE_LABEL[entry.tag] || (n => `${n} items`);
  const items = Array.isArray(entry.items) ? entry.items : [];
  const titleText = labelFn(entry.count);
  const nextTimes = items.map(i => i.next_at || (Array.isArray(i.next_times) && i.next_times[0])).filter(Boolean).sort();
  const nextVal = nextTimes[0] || null;
  const nextText = nextVal ? scheduledFormatNextRelative(nextVal, tz, now) : '';
  const nextTip = nextVal ? scheduledFormatInstantWords(nextVal, tz) : '';
  const kind = items[0]?.kind || 'reminder';

  const seenWho = new Set();
  const uniqueWho = [];
  for (const item of items) {
    for (const w of Array.isArray(item.who) ? item.who : []) {
      if (!w || !w.name) continue;
      const key = `${w.kind || ''}:${w.id || w.name}`;
      if (seenWho.has(key)) continue;
      seenWho.add(key);
      uniqueWho.push(w);
    }
  }
  const whoHtml = scheduledWhoHtml(uniqueWho);
  const metaParts = [whoHtml];
  if (items.length === 1) {
    const only = items[0];
    const detail = entry.tag === 'calendar_alert' && only.name && only.name !== titleText ? only.name : '';
    const whenText = scheduledWhenWords(only);
    const lastText = scheduledFormatLastWords(only, tz, now);
    if (detail) metaParts.push(`<span>${e(detail)}</span>`);
    if (whenText && (!detail || !/^Once$/i.test(whenText))) metaParts.push(`<span>${e(whenText)}</span>`);
    if (lastText) metaParts.push(`<span>${e(lastText)}</span>`);
  } else if (items.length > 1) {
    const whenTexts = [...new Set(items.map(i => scheduledWhenWords(i)).filter(Boolean))];
    if (whenTexts.length) {
      const whenSummary = whenTexts.length === 1
        ? whenTexts[0]
        : `${whenTexts.slice(0, 2).join(', ')}${whenTexts.length > 2 ? `, +${whenTexts.length - 2} more` : ''}`;
      metaParts.push(`<span>${e(whenSummary)}</span>`);
    }
  }
  const metaHtml = metaParts.filter(Boolean).join('<span class="sched-sep" aria-hidden="true">·</span>');

  const statuses = [...new Set(items.map(i => i.status).filter(Boolean))];
  const statusText = statuses.includes('due') ? 'due' : (statuses.length === 1 ? statuses[0] : '');
  const cleanStatus = String(statusText).replace(/[^a-z0-9_-]/gi, '');
  const tip = items.length === 1 ? scheduledRowTooltip(items[0], tz) : '';

  return `<div class="trow agwork-row sched-row sched-collapsed" data-collapse-group="${e(entry.tag)}"${tip ? ` title="${e(tip)}"` : ''}>
    ${scheduledKindIcon(kind)}
    <div class="agwork-main sched-main">
      <p class="ttl">${e(titleText)}</p>
      ${metaHtml ? `<small class="task-snooze-label agwork-line sched-line">${metaHtml}</small>` : ''}
    </div>
    ${(nextText || statusText) ? `<span class="agwork-tail sched-tail">
      ${nextText ? `<span class="sched-next"${nextTip ? ` title="${e(nextTip)}"` : ''}>${e(nextText)}</span>` : ''}
      ${statusText ? `<span class="sched-status sched-status-${e(cleanStatus)}">${e(statusText)}</span>` : ''}
    </span>` : ''}
  </div>`;
}

function scheduledRenderHistoryRow(entry, tz) {
  const e = scheduledSafeEsc;
  const whoHtml = scheduledWhoHtml(entry.who);
  const projectText = entry.project?.name || '';
  const whenText = scheduledFormatInstantWords(entry.fired_at, tz);
  const summaryText = entry.summary ? String(entry.summary).slice(0, 120) : '';
  const metaParts = [whoHtml, projectText ? `<span>${e(projectText)}</span>` : '', whenText ? `<span>${e(whenText)}</span>` : '', summaryText ? `<span>${e(summaryText)}</span>` : ''].filter(Boolean);
  const costText = typeof entry.cost_usd === 'number' ? `$${entry.cost_usd.toFixed(4)}` : '';
  const cleanOutcome = String(entry.outcome || '').replace(/[^a-z0-9_-]/gi, '');
  return `<div class="trow agwork-row sched-row" data-kind="${e(entry.kind)}" data-history-id="${e(entry.id)}">
    ${scheduledKindIcon(entry.kind)}
    <div class="agwork-main sched-main">
      <p class="ttl">${e(entry.name || entry.id)}</p>
      ${metaParts.length ? `<small class="task-snooze-label agwork-line sched-line">${metaParts.join('<span class="sched-sep" aria-hidden="true">·</span>')}</small>` : ''}
    </div>
    ${(costText || entry.outcome) ? `<span class="agwork-tail sched-tail">
      ${costText ? `<span class="sched-cost">${e(costText)}</span>` : ''}
      ${entry.outcome ? `<span class="sched-status sched-status-${e(cleanOutcome)}">${e(entry.outcome)}</span>` : ''}
    </span>` : ''}
  </div>`;
}

function scheduledItemKey(item) {
  return `${item?.kind || ''}:${item?.id || ''}`;
}

function scheduledRenderSections(data, { view = 'all', filters = {}, now = Date.now() } = {}) {
  const e = scheduledSafeEsc;
  const tz = scheduledOperationalZone(data);
  const groups = data?.groups || {};
  const sections = SCHED_VIEWS.filter(v => v.id !== 'all' && (view === 'all' || view === v.id));
  const seenItems = new Set();
  const blocks = [];
  for (const sec of sections) {
    const rawItems = Array.isArray(groups[sec.id]) ? groups[sec.id] : [];
    const filtered = [];
    const seenHistory = new Set();
    for (const item of rawItems) {
      if (!scheduledFilterMatches(item, filters)) continue;
      if (sec.id === 'history') {
        const hk = item.id || '';
        if (hk && seenHistory.has(hk)) continue;
        if (hk) seenHistory.add(hk);
      } else {
        const key = scheduledItemKey(item);
        if (seenItems.has(key)) continue;
        seenItems.add(key);
      }
      filtered.push(item);
    }
    if (view === 'all' && !filtered.length) continue;
    let bodyHtml;
    if (!filtered.length) {
      bodyHtml = '<div class="sched-empty">Nothing in this view.</div>';
    } else if (sec.id === 'history') {
      bodyHtml = filtered.map(entry => scheduledRenderHistoryRow(entry, tz)).join('');
    } else {
      bodyHtml = scheduledGroupDisplayRows(filtered)
        .map(row => row.collapsed ? scheduledRenderCollapsedRow(row, tz, now) : scheduledRenderItemRow(row.item, tz, now))
        .join('');
    }
    blocks.push(`<section class="tsec sched-sec" data-section="${e(sec.id)}">
      <div class="tsh"><h2>${e(sec.label)}</h2><span class="c">${filtered.length}</span></div>
      <div class="tsi sched-list">${bodyHtml}</div>
    </section>`);
  }
  if (!blocks.length) {
    return '<div class="sched-empty">No scheduled items match the current filters.</div>';
  }
  return blocks.join('');
}

function scheduledRenderShell(data, stateObj) {
  const e = scheduledSafeEsc;
  const tz = scheduledOperationalZone(data);
  const facets = data?.facets || {};
  const viewTabs = SCHED_VIEWS.map(v =>
    `<button type="button" class="sched-vbtn" data-sched-view="${e(v.id)}" aria-pressed="${stateObj.view === v.id}">${e(v.label)}</button>`
  ).join('');
  const agentOpts = ['<option value="">All agents</option>',
    ...(facets.agents || []).map(a => `<option value="${e(a.id)}"${stateObj.filters.agent === a.id ? ' selected' : ''}>${e(a.name)}</option>`)].join('');
  const kindOpts = ['<option value="">All kinds</option>',
    ...(facets.kinds || []).map(k => `<option value="${e(k)}"${stateObj.filters.kind === k ? ' selected' : ''}>${e(SCHED_KIND_LABEL[k] || k)}</option>`)].join('');
  const projectOpts = ['<option value="">All scopes</option>',
    `<option value="global"${stateObj.filters.project === 'global' ? ' selected' : ''}>Global</option>`,
    ...(facets.projects || []).map(p => `<option value="${e(p.id)}"${stateObj.filters.project === p.id ? ' selected' : ''}>${e(p.name)}</option>`)].join('');
  return `<section class="sched" aria-label="Scheduled">
    <header class="sched-head">
      <div class="sched-views" role="group" aria-label="Scheduled views">${viewTabs}</div>
      <div class="sched-filters">
        <select class="sched-select" data-sched-filter="agent" aria-label="Filter by agent">${agentOpts}</select>
        <select class="sched-select" data-sched-filter="kind" aria-label="Filter by kind">${kindOpts}</select>
        <select class="sched-select" data-sched-filter="project" aria-label="Filter by project">${projectOpts}</select>
        <span class="sched-tz muted small" title="Operational timezone">${e(tz)}</span>
      </div>
    </header>
    <div class="sched-body">${data ? scheduledRenderSections(data, stateObj) : '<div class="sched-empty">Loading scheduled items…</div>'}</div>
  </section>`;
}

function scheduledMount(p) {
  if (!agentPaneViewAllowed(p.workspaceRole, 'scheduled')) return;
  const host = $('#agpad-body', p.el);
  if (!host) return;
  host.classList.add('sched-host');
  const saved = p.scheduledState || {};
  const s = {
    view: saved.view || 'all',
    filters: { agent: saved.filters?.agent || '', kind: saved.filters?.kind || '', project: saved.filters?.project || '' },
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

  function paint() {
    if (s.closed || !host.isConnected) return;
    if (s.error && !s.data) {
      host.innerHTML = `<div class="sched-error">${scheduledSafeEsc(s.error)}</div>`;
      return;
    }
    host.innerHTML = scheduledRenderShell(s.data, s);
    host.querySelectorAll('[data-sched-view]').forEach(btn => {
      btn.onclick = () => {
        s.view = btn.dataset.schedView || 'all';
        paint();
      };
    });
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
      s.error = typeof uiFailure === 'function' ? uiFailure(error, { load: true }) : (error?.message || 'Unable to load scheduled items.');
      if (!s.data) paint();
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
