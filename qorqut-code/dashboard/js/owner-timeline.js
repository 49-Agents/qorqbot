'use strict';
const OWNER_TIMELINE_KEY = 'qorqut.timeline.ownerMessages';
// Holds the switch for this page even when storage refuses the write.
let ownerTimelineOverride = null;
function ownerTimelineShown() {
  try { return localStorage.getItem(OWNER_TIMELINE_KEY) !== 'off'; } catch { return true; }
}
function ownerTimelineSetShown(shown) {
  try { localStorage.setItem(OWNER_TIMELINE_KEY, shown ? 'on' : 'off'); } catch {}
  ownerTimelineOverride = shown;
  document.dispatchEvent(new CustomEvent('owner-timeline-toggle', {detail: {shown}}));
}
function ownerTimelineIsShown() { return ownerTimelineOverride ?? ownerTimelineShown(); }
function ownerTimelineToggleHtml() {
  return `<button type="button" class="owner-timeline-toggle" role="switch" aria-checked="${ownerTimelineIsShown()}" data-owner-timeline-toggle>
<span class="owner-timeline-switch" aria-hidden="true"></span>Your messages</button>`;
}
document.addEventListener('click', event => {
  if (event.target.closest?.('[data-owner-timeline-toggle]')) ownerTimelineSetShown(!ownerTimelineIsShown());
});
document.addEventListener('owner-timeline-toggle', event => {
  for (const button of document.querySelectorAll('[data-owner-timeline-toggle]')) button.setAttribute('aria-checked', String(event.detail.shown));
});
// Your own messages in [since, until].
async function ownerTimelineLoad({since, until} = {}) {
  const found = [], seen = new Set();
  let cursor = null, page = 0;
  do {
    const data = coreData(await post('/root/operations/conversation_history_search', {scope: 'global', since, until, limit: 100, text_limit: 600, ...(cursor && {cursor})}));
    if (!Array.isArray(data.items)) throw Error('Invalid messages response');
    found.push(...data.items.filter(item => item.by === 'owner'));
    cursor = data.next_cursor || null;
    if (cursor && seen.has(cursor)) throw Error('Message pagination did not advance.');
    seen.add(cursor);
  } while (cursor && ++page < 5);
  return found;
}
function ownerTimelineActionAt(action) {
  const {precision, instant, date, hour} = action.occurred || {};
  if (precision === 'instant' && instant) return Date.parse(instant);
  if (date && typeof sjInstant === 'function') return sjInstant(date, precision === 'hour' ? hour : 0).getTime();
  return Date.parse(action.recorded_at || action.created_at || '') || 0;
}
function ownerTimelinePlace({channel, via, agent, source}) {
  if (channel === 'chat') return via === 'telegram' ? 'on Telegram' : agent?.role === 'ordubashy' || !agent?.name ? 'in Chat' : `in ${agent.name}'s chat`;
  const title = source?.title;
  if (channel === 'note') return title ? `note on “${title}”` : 'note';
  return title ? `${source.type === 'signoff' ? 'in' : 'on'} “${title}”` : 'in a thread';
}
function ownerTimelinePlaceKey({channel, agent, via, source}) {
  return channel === 'chat' ? `chat:${agent?.id || ''}:${via || ''}` : `${channel}:${source?.type}:${source?.id}`;
}
function ownerTimelineTime(ms) {
  const at = new Date(ms).toISOString(), day = sjParts(at).date, today = sjToday();
  const label = day === today ? 'Today' : day === sjAddDays(today, -1) ? 'Yesterday' : sjDayLabel(day, {year: 'numeric'});
  return `${label} · ${sjTime(at)}`;
}
// Newest first. Messages to one place, at most ten minutes apart with no action between, make one entry.
function ownerTimelineMerge(actions, messages) {
  const entries = actions.map(action => ({kind: 'action', at: ownerTimelineActionAt(action), action}));
  const times = entries.map(entry => entry.at);
  let group;
  for (const {item, at} of messages.map(item => ({item, at: Date.parse(item.at) || 0})).sort((a, b) => a.at - b.at)) {
    const place = ownerTimelinePlaceKey(item);
    if (group && place === group.place && at - group.last <= 600000 && !times.some(time => time > group.last && time < at)) {
      group.items.push(item);
      group.last = at;
    } else entries.push(group = {kind: 'messages', at, last: at, place, items: [item]});
  }
  // Equal times put messages first: they led to the action.
  return entries.sort((a, b) => b.at - a.at || (a.kind === 'messages' ? -1 : 1));
}
function ownerTimelineQuote(item) {
  return item.redacted ? '<span class="owner-timeline-private">Private message</span>' : `“${esc(item.text || '')}${item.truncated ? '…' : ''}”`;
}
// The three earliest records that followed any of the messages.
function ownerTimelineThen(items) {
  const lines = [];
  let omitted = 0;
  for (const {followed_by: followed} of items) {
    if (followed?.reply) lines.push({at: followed.reply.at, text: `Replied: ${followed.reply.preview || ''}`});
    for (const record of followed?.records || []) lines.push({at: record.at, text: record.change || 'Record changed'});
    omitted += followed?.more_records || 0;
  }
  if (!lines.length) return '';
  const extra = Math.max(0, lines.length - 3) + omitted;
  const shown = lines.sort((a, b) => Date.parse(a.at) - Date.parse(b.at)).slice(0, 3).map(line => `<p><span>Then ${esc(sjTime(line.at))}</span> ${esc(line.text)}</p>`);
  return `<div class="owner-timeline-then">${shown.join('')}${extra > 0 ? `<p><span>+ ${extra} more</span></p>` : ''}</div>`;
}
function ownerTimelineRow(entry) {
  const [first, ...rest] = entry.items;
  return `<li class="owner-timeline-row" data-owner-message="${esc(first.id)}">
<span class="owner-timeline-icon"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round" aria-hidden="true"><path d="M3 3.5h10a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1H8l-3 2.5v-2.5H3a1 1 0 0 1-1-1v-6a1 1 0 0 1 1-1Z"/></svg></span>
<time datetime="${esc(first.at)}">${esc(ownerTimelineTime(entry.at))} · You · ${esc(ownerTimelinePlace(first))}</time>
<p class="owner-timeline-text" title="${esc(first.redacted ? '' : first.text || '')}">${ownerTimelineQuote(first)}</p>
${rest.length ? `<details class="owner-timeline-more"><summary>+ ${rest.length} more message${rest.length === 1 ? '' : 's'}</summary>
${rest.map(item => `<p class="owner-timeline-text">${ownerTimelineQuote(item)}</p>`).join('')}</details>` : ''}${ownerTimelineThen(entry.items)}
</li>`;
}
function ownerTimelineActionRow(action) {
  const by = action.attribution === 'recorded' ? `<small>Recorded by ${esc(action.recorded_by?.name || 'unknown')}</small>` : '';
  return `<li><time>${esc(acOccurred(action))}</time><p>${esc(action.text || action.summary || 'Recorded action')}</p>${by}</li>`;
}
// The 24 hours before `data-until`, read once per host; a failed read may be retried by mounting again.
async function ownerTimelineReportMount(host) {
  if (!host || host.dataset.mounted) return;
  host.dataset.mounted = '1';
  const end = Date.parse(host.dataset.until || ''), start = end - 24 * 3600000;
  host.innerHTML = `<div class="owner-timeline-report-head"><h3>Timeline</h3>${ownerTimelineToggleHtml()}</div>
<p class="owner-timeline-report-status" role="status">Loading the timeline…</p><ol class="owner-timeline-report-list"></ol>`;
  const status = host.querySelector('[role="status"]'), list = host.querySelector('ol');
  if (!Number.isFinite(end)) return void (status.textContent = 'The timeline for this report is unavailable.');
  let actions = [], messages = [], failed = false;
  const paint = () => {
    const shown = ownerTimelineIsShown();
    const entries = ownerTimelineMerge(actions, shown ? messages : []);
    list.innerHTML = entries.map(entry => entry.kind === 'action' ? ownerTimelineActionRow(entry.action) : ownerTimelineRow(entry)).join('');
    status.textContent = entries.length ? (failed && shown ? 'Your messages are unavailable.' : '') : 'Nothing was recorded in the 24 hours before this report.';
    status.hidden = !status.textContent;
  };
  const toggled = () => host.isConnected ? paint() : document.removeEventListener('owner-timeline-toggle', toggled);
  document.addEventListener('owner-timeline-toggle', toggled);
  const since = new Date(start).toISOString(), until = new Date(end).toISOString();
  const readActions = async () => {
    const found = new Map(), seen = new Set(), range = {since: sjParts(since).date, until: sjParts(until).date, limit: 200};
    let cursor = null, page = 0;
    do {
      const data = coreData(await post('/root/operations/actions_list', {...range, ...(cursor && {cursor})}));
      if (!Array.isArray(data.actions)) throw Error('Invalid actions response');
      for (const action of data.actions) found.set(action.action_id, action);
      cursor = data.next_cursor || null;
      if (cursor && seen.has(cursor)) throw Error('Action pagination did not advance.');
      seen.add(cursor);
    } while (cursor && ++page < 10);
    return [...found.values()].filter(action => {
      const at = ownerTimelineActionAt(action);
      return at >= start && at <= end;
    });
  };
  const [done, said] = await Promise.allSettled([readActions(), ownerTimelineLoad({since, until})]);
  if (!host.isConnected) return;
  if (done.status === 'rejected') {
    status.textContent = 'The timeline for this report could not be loaded.';
    host.dataset.mounted = '';
    return;
  }
  actions = done.value;
  messages = said.value || [];
  failed = said.status === 'rejected';
  paint();
}
