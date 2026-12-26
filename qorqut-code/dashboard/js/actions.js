// Completed Actions stay readable through their linked records and discussions.
const acOp = (name, body) => post(`/root/operations/${name}`, body).then(coreData);
function acOccurred(action) {
  const {date, precision, instant, time_zone, hour} = action.occurred || {};
  const today = sjToday();
  let day = 'Undated';
  if (date) day = date === today ? 'Today' : date === sjAddDays(today, -1) ? 'Yesterday' : sjDayLabel(date, {year: 'numeric'});
  if (precision === 'instant' && instant) return `${day} · ${sjTime(instant, time_zone || SJ_ZONE)}`;
  if (precision === 'hour') return `${day} · ${String(hour).padStart(2, '0')}:00`;
  return precision === 'day' ? `${day} · time unknown` : day;
}
function acPerson({attribution, performed_by: performed, recorded_by: recorded}) {
  if (attribution === 'performed' && performed) {
    return performed.id === recorded?.id ? performed.name : `${performed.name} · recorded by ${recorded?.name || 'unknown'}`;
  }
  return recorded ? `Recorded by ${recorded.name}` : 'Unknown recorder';
}
function acRowHtml(action) {
  const icons = new Map([
    ['global-systems', AICONS.code],
    ['global-operational', AICONS.globe],
    ['project-operational', '<path d="m2 7 4.41-4.41A2 2 0 0 1 7.83 2h8.34a2 2 0 0 1 1.42.59L22 7"/><path d="M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8"/><path d="M15 22v-4a2 2 0 0 0-2-2h-2a2 2 0 0 0-2 2v4"/><path d="M2 7h20"/>'],
  ]);
  const icon = `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${icons.has(action.category) ? icons.get(action.category) : '<circle cx="12" cy="12" r="3"/>'}</svg>`;
  const category = esc(action.category || 'Unclassified');
  const refs = Object.entries(action.refs || {}).filter(([key]) => key !== 'task');
  const projects = (action.projects || []).map(b => esc(b.name || b.slug || 'Project'));
  const hasTask = typeof action.refs?.task === 'string' && action.refs.task;
  const meta = [`<time>${esc(acOccurred(action))}</time>`, `<span>${esc(acPerson(action))}</span>`, `<span>${category}</span>`,
    projects.length ? `<span>${projects.join(', ')}</span>` : '', ...(action.tags || []).map(tag => `<span class="ac-tag">${esc(tag)}</span>`)];
  const extra = refs.map(([key, ref]) => {
    const shown = /^https?:\/\//.test(ref) ? `<a href="${esc(ref)}" target="_blank" rel="noopener">${esc(ref)}</a>` : esc(ref);
    return `<div><span class="muted">${esc(key)}</span> ${shown}</div>`;
  });
  const details = refs.length || action.detail ? `<details class="ac-row-details"><summary>Details</summary>${action.detail ? `<p>${esc(action.detail)}</p>` : ''}${extra.join('')}</details>` : '';
  return `<article class="ac-row${action.withdrawn ? ' withdrawn' : ''}">
<div class="ac-row-main"><span class="ac-row-cat" title="${category}">${icon}</span>
<p class="ac-row-text">${esc(action.text)}</p>
${hasTask ? `<button class="ltask" type="button" data-ac-task title="Open related task" aria-label="Open related task">${T_VIEW_ICON.tasks}</button>` : ''}
${action.withdrawn ? '<span class="ac-withdrawn">Withdrawn</span>' : ''}</div>
<div class="ac-row-meta">${meta.join('')}</div>
${details}
<details class="ac-row-discussion" data-ac-discussion><summary>Discussion and earlier versions</summary><div class="ac-discussion-body"></div></details>
</article>`;
}
const acDiscussions = new Set();
function acDiscussionsDispose({detachedOnly = false} = {}) {
  for (const handle of [...acDiscussions]) if (!detachedOnly || !handle.host.isConnected) handle.dispose();
}
// Comments belong to the discussion only and the shared Chat view is read-only (the backend refuses them as
// channel_required); revisions and Follow are not Chat controls.
function acDiscussionMount(host, action, options = {}) {
  const op = options.op || acOp;
  if (host._acDiscussion) return host._acDiscussion;
  acDiscussionsDispose({detachedOnly: true});
  const {action_id} = action;
  let messages = [], participants = [], cursor = null, loading = false, alive = true, seq = 0;
  const versions = Array.from({length: action.revision}, (_, i) => action.revision - i)
    .map(n => `<option value="${n}">${n === action.revision ? 'Current' : `Version ${n}`}</option>`);
  const follow = (on, label) => `<button type="button" class="btn-line btn-sm" data-follow="${on}">${label}</button>`;
  host.innerHTML = `<div class="ac-revisions"><label>Version<select aria-label="Action version">${versions.join('')}</select></label><div class="ac-revision-text" role="status"></div></div>
<div class="ac-follow">${follow(true, 'Follow')}${follow(false, 'Unfollow')}</div>
<div class="ac-chat"></div><p class="muted ac-private-note">Comments from the owner go through the private conversation with Ordubashy.</p><p class="ferr" role="alert" hidden></p>`;
  const problem = host.querySelector('.ferr');
  const fail = (error, load = false) => {
    if (!alive) return;
    problem.textContent = uiFailure(error, {load});
    problem.hidden = false;
  };
  const name = id => {
    const person = participants.find(p => p.id === id);
    return person?.display_name || person?.name || 'Unknown';
  };
  const chat = mountChatView(host.querySelector('.ac-chat'), {logLabel: 'Action discussion', olderLabel: 'Older messages',
    onFilePreview: ref => agentFilePreviewOpen(ref), onOlder: () => load(true)});
  const entry = message => {
    const {author_id: author, recorder_id: recorder} = message;
    let speaker = author ? name(author) : 'System';
    if (author && recorder && author !== recorder) {
      speaker += ` · ${message.attribution?.kind === 'owner_intent' ? 'interpreted' : 'recorded'} by ${message.recorder_name || name(recorder)}`;
    }
    return {key: message.id, speaker: message.kind === 'system' ? 'notice' : author && author === state.session?.principal_id ? 'user' : 'agent',
      recorder: message.recorder_kind === 'agent' ? 'agent' : undefined,
      text: message.body || '', timestamp: message.created_at, author: {name: speaker}, showAuthor: true};
  };
  const paint = scroll => {
    if (!alive) return;
    chat.render({entries: messages.map(entry), composer: {hidden: true},
      older: {visible: !!cursor, disabled: loading, label: 'Older messages'},
      empty: {text: messages.length ? '' : 'No discussion yet.'}}, {scroll});
  };
  async function load(more = false) {
    if (!alive || loading) return;
    loading = true;
    const mine = ++seq, stale = () => !alive || mine !== seq;
    if (more) paint('preserve');
    try {
      const result = await op('actions_thread_get', {action_id, limit: 20, ...(more && cursor ? {cursor} : {})});
      if (stale()) return;
      const all = more ? [...result.messages, ...messages] : result.messages;
      messages = [...new Map(all.map(m => [m.id, m])).values()];
      participants = result.participants || participants;
      cursor = result.next_cursor;
      problem.hidden = true;
      loading = false;
      paint(more ? 'prepend' : 'auto');
    } catch (error) {
      if (stale()) return;
      loading = false;
      fail(error, true);
      if (more) paint('preserve');
    }
  }
  host.querySelector('select').onchange = async event => {
    const shown = host.querySelector('.ac-revision-text'), revision = Number(event.target.value);
    try {
      const result = await op('actions_get', {action_id, revision});
      if (alive) shown.textContent = result.action.text;
    } catch (error) {
      if (alive) shown.textContent = '';
      fail(error, true);
    }
  };
  host.querySelectorAll('[data-follow]').forEach(button => {
    button.onclick = async () => {
      const following = button.dataset.follow === 'true';
      try {
        await op('actions_follow', {action_id, following, idempotency_key: newRequestId()});
        say(following ? 'Following this action.' : 'No longer following this action.', {at: button});
        if (alive) problem.hidden = true;
      } catch (error) { fail(error); }
    };
  });
  const handle = {host,
    layout() { if (alive) chat.layout(); },
    dispose() {
      if (!alive) return;
      alive = false;
      acDiscussions.delete(handle);
      delete host._acDiscussion;
      chat.dispose();
    }};
  host._acDiscussion = handle;
  acDiscussions.add(handle);
  paint('auto');
  chat.layout();
  load();
  return handle;
}
// The one Action reader, for linked Action rows and the record workspace.
function acActionReader(host, action, options = {}) {
  if (!host) return null;
  const value = {...action, action_id: action.action_id || action.id};
  const row = document.createElement('article');
  row.className = 'ac-row ac-action-reader';
  row.innerHTML = acRowHtml(value);
  row.querySelector('.ac-row-text')?.classList.add('rw-action-text');
  host.replaceChildren(row);
  const section = row.querySelector('[data-ac-discussion]');
  let discussion;
  if (section) {
    section.open = true;
    discussion = acDiscussionMount(section.querySelector('.ac-discussion-body'), value, {op: options.op});
  }
  return {dirty: () => false, hasUnsaved: () => false, el: row,
    dispose() {
      discussion?.dispose();
      host.replaceChildren();
    }};
}
