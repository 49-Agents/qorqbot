T_VIEW_LABEL.timeline = 'Timeline';
T_VIEW_ICON.timeline = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><path d="M6 3v18M11 5h9M11 12h6M11 19h9"/><circle cx="6" cy="5" r="2"/><circle cx="6" cy="12" r="2"/><circle cx="6" cy="19" r="2"/></svg>';
const AGENT_TIMELINE_CHEVRON = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 4 4 4-4 4"/></svg>';
// 'ordubashy' is the coordinator; any other pane is limited to its own agent's Actions.
function agentTimelineEveryone(p) { return p.workspaceRole === 'ordubashy'; }
function agentTimelineScope(p) { return agentTimelineEveryone(p) ? {} : {performer: p.agentId}; }
function agentTimelineEvidence(key, value) {
  const href = safeLinkUrl(value);
  if (href) return `<a class="safe-link" href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(value)}</a>`;
  return `<button type="button" class="agent-timeline-reference" data-evidence-key="${esc(key)}" aria-label="${/^(task|signoff|document|upload)$/.test(key) ? 'Open' : 'Copy'} ${esc(key)} reference">${esc(value)}</button>`;
}
// An evidence ID carries no scope: look for it in Global and in each project the action names.
async function agentTimelineResolve(action, key, id) {
  const known = projectId => (state.projects || []).find(item => (item.id || item.project_id) === projectId)?.slug;
  const scopes = new Map([[null, null]]), matches = [];
  for (const project of action.projects || []) {
    const slug = project.slug || known(project.id);
    if (slug) scopes.set(project.id, slug);
  }
  const own = action.project_id && known(action.project_id);
  if (own) scopes.set(action.project_id, own);
  const missing = error => { if (!['not_found', 'validation_error'].includes(error.code)) throw error; };
  for (const [projectId, slug] of scopes) {
    let record;
    try {
      if (key === 'signoff') record = coreData(await api(`${slug ? `/project/${encodeURIComponent(slug)}` : '/root'}/signoffs/${encodeURIComponent(id)}`)).signoff;
      else if (key === 'task') record = (await workCall(slug, 'tasks_get', {task_id: id})).task;
      else for (const operation of ['notes_get', 'context_get', 'assets_get']) {
        try {
          const data = await workCall(slug, operation, {[operation === 'assets_get' ? 'asset_id' : 'document_id']: id});
          record = data.document || data.asset;
          break;
        } catch (error) { missing(error); }
      }
      if (record?.id === id) matches.push({record, projectId, slug});
    } catch (error) { missing(error); }
  }
  if (matches.length !== 1) throw Error(matches.length ? 'This reference matches more than one project.' : 'This reference is no longer available.');
  return matches[0];
}
async function agentTimelineOpenEvidence(p, button) {
  const timeline = p.timeline, key = button.dataset.evidenceKey;
  const action = timeline?.rows?.find(row => row.action_id === button.closest('[data-action-id]')?.dataset.actionId);
  const value = action?.refs?.[key];
  if (!value || !agentTimelineCurrent(p, timeline)) return;
  const {date} = timeline;
  const current = () => agentTimelineCurrent(p, timeline) && timeline.date === date
    && timeline.rows?.some(row => row.action_id === action.action_id && row.refs?.[key] === value);
  const report = message => say(message, {at: button, error: true});
  button.disabled = true;
  try {
    if (!/^(task|signoff|document|upload)$/.test(key)) return await copyFrom(button, value);
    const {record, projectId, slug} = await agentTimelineResolve(action, key, value);
    if (!current()) return;
    if (key === 'task') await taskOpenReference({...record, project_id: projectId, project_slug: slug});
    else if (key === 'signoff') await sgAttentionNavigate(slug, value);
    else await workOpenLink({project: slug, error: error => report(uiFailure(error, {load: true}))},
      {resource_type: 'documents', resource_id: value, current: {kind: record.kind, label: record.metadata?.title || record.title || 'Document'}});
  } catch (error) {
    if (current()) report(error.message || uiFailure(error, {load: true}));
  } finally { button.disabled = false; }
}
function agentTimelineRow(action, everyone = false) {
  const {precision, instant, time_zone: zone} = action.occurred || {};
  const refs = Object.entries(action.refs || {});
  const meta = everyone || action.attribution === 'recorded' ? [acPerson(action)] : [];
  if (zone && zone !== SJ_ZONE) meta.push(zone);
  const content = `<div class="agent-timeline-copy">
<p class="agent-timeline-text">${esc(action.text)}</p>
${meta.length ? `<p class="agent-timeline-meta">${meta.map(esc).join(' · ')}</p>` : ''}</div>`;
  return `<li class="agent-timeline-row" data-action-id="${esc(action.action_id || '')}">
<time${precision === 'instant' && instant ? ` datetime="${esc(instant)}"` : ''}>${esc(acOccurred(action))}</time>
${refs.length || action.detail ? `<details class="agent-timeline-entry">
<summary>${content}<span class="agent-timeline-expand">${AGENT_TIMELINE_CHEVRON}</span></summary>
<div class="agent-timeline-evidence" aria-label="Evidence">
${action.detail ? `<p>${renderSafeLinks(action.detail)}</p>` : ''}
${refs.length ? `<dl>${refs.map(([name, value]) => `<dt>${esc(name)}</dt><dd>${agentTimelineEvidence(name, value)}</dd>`).join('')}</dl>` : ''}
</div></details>` : content}
</li>`;
}
function agentTimelineMount(p) {
  const body = $('#agpad-body', p.el);
  if (!body || !p.agentId || !agentPaneViewAllowed(p.workspaceRole, 'timeline')) return;
  body.innerHTML = `<section class="agent-timeline" aria-label="Ordubashy action timeline">
<header class="agent-timeline-header">
<div class="agent-timeline-title"><h2 class="agent-timeline-heading">Timeline</h2>${typeof ownerTimelineToggleHtml === 'function' ? ownerTimelineToggleHtml() : ''}</div>
<div class="agent-timeline-nav" role="group" aria-label="Timeline date">
<button type="button" data-day="previous" aria-label="Previous day" title="Previous day">${AGENT_TIMELINE_CHEVRON}</button>
<input class="inp" type="date" aria-label="Action date" disabled>
<button type="button" data-day="next" aria-label="Next day" title="Next day">${AGENT_TIMELINE_CHEVRON}</button>
<button type="button" data-day="today" hidden>Today</button>
</div>
</header>
<div class="agent-timeline-caption"><p role="status" aria-live="polite" data-status>Loading actions…</p><span data-zone></span></div>
<div class="agent-timeline-error" hidden><p role="alert"></p><button type="button" class="btn-line btn-sm" data-retry>Try again</button></div>
<div class="agent-timeline-empty" hidden><button type="button" data-latest>Latest recorded day ${AGENT_TIMELINE_CHEVRON}</button></div>
<ol class="agent-timeline-list" aria-label="Recorded actions, newest first"></ol>
<button type="button" class="btn-line btn-sm" data-more hidden>Load more</button>
</section>`;
  const root = body.firstElementChild, find = selector => root.querySelector(selector), input = find('input');
  const timeline = p.timeline = {root, date: p.timelineDate || '', ready: false, loading: false, seq: 0, next: 0,
    rows: null, cursor: null, cursors: new Set(), error: '', messages: null};
  // `apply` gets the answer only while this timeline still waits for it.
  const request = async (read, apply) => {
    const seq = ++timeline.seq, stale = () => !agentTimelineCurrent(p, timeline) || seq !== timeline.seq;
    timeline.loading = true;
    timeline.error = '';
    agentTimelinePaint(p);
    try {
      const data = await read();
      if (stale()) return;
      timeline.loading = false;
      apply(data);
    } catch (error) {
      if (stale()) return;
      timeline.loading = false;
      timeline.error = uiFailure(error, {load: true});
      agentTimelinePaint(p);
    }
  };
  const initialize = () => request(() => uiReads.read('actions-config', () => acOp('actions_config_get', {})), config => {
    sjConfigure(config);
    timeline.ready = true;
    p.timelineDate = timeline.date = timeline.date && timeline.date <= sjToday() ? timeline.date : sjToday();
    void agentTimelineRefresh(p);
  });
  const choose = date => {
    if (!date || date > sjToday()) return void (input.value = timeline.date);
    p.timelineDate = timeline.date = date;
    Object.assign(timeline, {rows: null, cursor: null, signature: '', error: '', messages: null, messagesAt: 0, messagesError: '', loading: false});
    timeline.cursors.clear();
    timeline.seq++;
    find('ol').innerHTML = '';
    void agentTimelineRefresh(p);
  };
  root.addEventListener('click', event => {
    const button = event.target.closest('[data-evidence-key]');
    if (button && !button.disabled) void agentTimelineOpenEvidence(p, button);
  });
  input.onchange = () => choose(input.value);
  root.querySelectorAll('[data-day]').forEach(button => button.onclick = () => {
    const {day} = button.dataset;
    if (timeline.ready) choose(day === 'today' ? sjToday() : sjAddDays(timeline.date, day === 'previous' ? -1 : 1));
  });
  find('[data-latest]').onclick = async () => {
    if (!timeline.ready || timeline.loading) return;
    return request(() => acOp('actions_list', {...agentTimelineScope(p), limit: 1}), data => {
      const date = data.actions[0]?.occurred?.date;
      if (date) return choose(date);
      timeline.error = 'No dated actions have been recorded yet.';
      agentTimelinePaint(p);
    });
  };
  find('[data-more]').onclick = () => agentTimelineRefresh(p, true);
  find('[data-retry]').onclick = () => timeline.ready ? agentTimelineRefresh(p, timeline.moreFailed) : initialize();
  const toggled = () => {
    timeline.signature = '';
    timeline.messagesAt = 0;
    agentTimelinePaint(p);
    void agentTimelineRefresh(p);
  };
  document.addEventListener('owner-timeline-toggle', toggled);
  p.workspaceDispose = () => {
    timeline.seq++;
    document.removeEventListener('owner-timeline-toggle', toggled);
    if (p.timeline === timeline) p.timeline = null;
  };
  void initialize();
}
function agentTimelineCurrent(p, timeline) {
  return p.timeline === timeline && p.view === 'timeline' && agentPaneViewAllowed(p.workspaceRole, 'timeline') && agpadActive(p, true);
}
function agentTimelinePaint(p) {
  const t = p.timeline;
  if (!t || !agentTimelineCurrent(p, t)) return;
  const find = selector => t.root.querySelector(selector), today = sjToday(), shows = agentTimelineShowsMessages();
  Object.assign(find('input'), {disabled: !t.ready, max: today, value: t.date});
  find('[data-day="previous"]').disabled = !t.ready;
  find('[data-day="next"]').disabled = !t.ready || t.date >= today;
  find('[data-day="today"]').hidden = !t.ready || t.date === today;
  find('[data-latest]').disabled = !t.ready || t.loading;
  Object.assign(find('[data-zone]'), {textContent: t.ready ? SJ_ZONE : '', title: 'Times use the installation timezone. Newest first.'});
  const messages = agentTimelineMessages(t);
  const count = (n, noun) => `${n} ${noun}${n === 1 ? '' : 's'}`;
  find('[data-status]').textContent = t.rows === null ? (t.loading ? 'Loading actions…' : '')
    : (t.rows.length ? count(t.rows.length, 'recorded action') : 'No actions recorded for this day.')
      + (messages.length ? ` · ${count(messages.length, 'of your message')}` : '')
      + (t.messagesError && shows ? ` · ${t.messagesError}` : '');
  find('.agent-timeline-empty').hidden = t.rows === null || t.rows.length > 0 || !!t.error;
  find('.agent-timeline-error').hidden = !t.error;
  find('[role="alert"]').textContent = t.error;
  find('[data-retry]').disabled = t.loading;
  Object.assign(find('[data-more]'), {hidden: !t.cursor, disabled: t.loading, textContent: t.loading ? 'Loading…' : 'Load more'});
  if (t.rows === null) return;
  const signature = JSON.stringify([t.rows, messages]);
  if (signature === t.signature) return;
  // Open evidence and message groups stay open across repaints.
  const key = detail => {
    const {dataset} = detail.closest('[data-action-id],[data-owner-message]');
    return dataset.actionId || 'message:' + dataset.ownerMessage;
  };
  const expanded = new Set([...t.root.querySelectorAll('details[open]')].map(key));
  const everyone = agentTimelineEveryone(p);
  const draw = action => agentTimelineRow(action, everyone);
  find('ol').innerHTML = (messages.length
    ? ownerTimelineMerge(t.rows, messages).map(entry => entry.kind === 'action' ? draw(entry.action) : ownerTimelineRow(entry))
    : t.rows.map(draw)).join('');
  t.root.querySelectorAll('details').forEach(detail => { detail.open = expanded.has(key(detail)); });
  t.signature = signature;
}
// `more` appends the next older page; otherwise the day is reread to the depth already loaded.
async function agentTimelineRefresh(p, more = false) {
  const t = p.timeline;
  if (!t?.ready || t.loading || !agentTimelineCurrent(p, t) || !agpadActive(p) || more && !t.cursor) return;
  const seq = ++t.seq, {date} = t, cursor = more ? t.cursor : null, stale = () => !agentTimelineCurrent(p, t) || seq !== t.seq;
  const key = 'timeline:' + JSON.stringify([p.agentId, date]), cached = uiReads.peek(key);
  if (!more && t.rows === null && cached) {
    t.rows = cached.actions;
    t.cursor = cached.next_cursor;
  }
  t.loading = true;
  t.error = '';
  t.moreFailed = more;
  agentTimelinePaint(p);
  try {
    const read = after => acOp('actions_list', {...agentTimelineScope(p), since: date, until: date, limit: 50, ...(after && {cursor: after})});
    const first = more ? await read(cursor) : await uiReads.read(key, () => read());
    const data = {...first, actions: [...first.actions]}, visited = new Set(cursor ? [cursor] : []);
    const stuck = () => Error('Action pagination did not advance.');
    for (let pages = more ? 0 : t.cursors.size; pages && data.next_cursor; pages--) {
      if (stale()) return;
      if (visited.has(data.next_cursor)) throw stuck();
      visited.add(data.next_cursor);
      const page = await read(data.next_cursor);
      data.actions.push(...page.actions);
      data.next_cursor = page.next_cursor;
    }
    if (stale()) return;
    const next = data.next_cursor;
    if (next && (visited.has(next) || more && t.cursors.has(next))) throw stuck();
    if (more) t.cursors.add(cursor);
    else t.cursors = visited;
    t.rows = [...new Map((more ? [...t.rows, ...data.actions] : data.actions).map(row => [row.action_id, row])).values()];
    t.cursor = next;
    if (!more) await agentTimelineReadMessages(p, t, seq, date);
  } catch (error) {
    if (!stale()) t.error = uiFailure(error, {load: true});
  } finally {
    if (!stale()) {
      t.loading = false;
      t.next = Date.now() + AGPAD_POLL_MS;
      agentTimelinePaint(p);
    }
  }
}
function agentTimelineShowsMessages() { return typeof ownerTimelineIsShown === 'function' && ownerTimelineIsShown(); }
function agentTimelineMessages(t) {
  if (!agentTimelineShowsMessages() || !Array.isArray(t.messages) || t.messagesDate !== t.date) return [];
  if (!t.cursor || !t.rows?.length) return t.messages;
  // Hold back messages older than the loaded actions: they would sort below actions not loaded yet.
  const oldest = Math.min(...t.rows.map(ownerTimelineActionAt));
  return t.messages.filter(item => Date.parse(item.at) >= oldest);
}
// Reading messages hits the chat archive: at most once a minute for the shown day.
async function agentTimelineReadMessages(p, t, seq, date) {
  if (!agentTimelineShowsMessages() || t.messagesDate === date && Date.now() - t.messagesAt < 60000) return;
  const start = sjInstant(date), end = Math.min(Date.now(), sjInstant(sjAddDays(date, 1)).getTime() - 1);
  if (!Number.isFinite(start.getTime())) return;
  const stale = () => !agentTimelineCurrent(p, t) || seq !== t.seq;
  try {
    const items = await ownerTimelineLoad({since: start.toISOString(), until: new Date(end).toISOString()});
    if (stale()) return;
    t.messages = items;
    t.messagesDate = date;
    t.messagesError = '';
  } catch {
    if (stale()) return;
    t.messagesError = 'Your messages are unavailable';
  }
  t.messagesAt = Date.now();
}
function agentTimelineTick(p) {
  if (p.timeline?.ready && !p.timeline.loading && Date.now() >= p.timeline.next) void agentTimelineRefresh(p);
}
