// Read-only progress notes of a Task; they never enter message state or unread counts. `project` null is Global.
function taskActivityMount(host, task, project, adapter = {}) {
  if (!host) return null;
  const node = conversationEl;
  const button = text => Object.assign(node('button', 'quiet', text), {type: 'button'});
  host.replaceChildren();
  host.classList.add('task-activity');
  const content = node('div', 'task-activity-content'), readerHost = node('div', 'conversation-reference-reader');
  const head = node('div', 'task-activity-head'), count = node('span', 'task-activity-count');
  const refresh = button('Refresh'), older = button('Older activity');
  const status = node('p', 'task-activity-status muted'), list = node('div', 'task-activity-list');
  head.append(node('h4', '', 'Activity'), count, refresh);
  status.setAttribute('role', 'status');
  list.setAttribute('aria-label', 'Task progress notes');
  content.append(head, status, list, older);
  host.append(content, readerHost);
  readerHost.hidden = older.hidden = true;
  let alive = true, loading = false, generation = 0, opening = 0;
  let notes = [], cursor = null, pages = 1, total = 0;
  const opened = new Set();
  const reading = on => {
    content.hidden = on;
    readerHost.hidden = !on;
  };
  const reader = conversationReferenceMount(readerHost, () => { if (alive) reading(false); });
  const current = () => alive && host.isConnected;
  function clear() {
    notes = [];
    cursor = null;
    total = 0;
    opened.clear();
    opening++;
    reader.dispose();
    readerHost.replaceChildren();
    reading(false);
    paint();
  }
  async function openReference(ref) {
    if (ref.unavailable) return;
    const mine = ++opening, mineStill = () => current() && mine === opening;
    try {
      if (ref.type !== 'email') return void await (adapter.openReference ? adapter.openReference(ref) : taskProgressOpenReference(project, ref));
      const parsed = conversationEmailRef(ref);
      if (!parsed) throw new Error('Invalid email reference');
      if (typeof extensionsLoad === 'function') await extensionsLoad();
      if (!mineStill()) return;
      if (!CONVERSATION_REFERENCE_READERS.has(parsed.provider)) throw new Error('Email reader unavailable');
      reading(true);
      reader.open(parsed);
    } catch (_) {
      if (!mineStill()) return;
      reading(false);
      status.textContent = "Couldn't open this reference.";
    }
  }
  function entry(note) {
    const row = node('details', 'task-activity-entry'), summary = node('summary'), detail = node('div', 'task-activity-detail');
    const author = conversationPersonName(note);
    const time = node('time', 'task-activity-time', sjTime(note.created_at));
    time.dateTime = note.created_at || '';
    time.title = sjDateTime(note.created_at);
    const chevron = node('span', 'task-activity-chevron', '›');
    chevron.setAttribute('aria-hidden', 'true');
    row.open = opened.has(note.id);
    summary.append(node('span', 'task-activity-preview', messagePreview(note.body, note.summary) || 'Progress note'),
      node('span', 'task-activity-actor', author), time, chevron);
    const {author_id, recorder_id} = note;
    if (author_id && recorder_id && author_id !== recorder_id) {
      const how = note.attribution?.kind === 'owner_intent' ? 'interpreted' : 'recorded';
      detail.append(node('p', 'muted', `${author} · ${how} by ${note.recorder_name || 'Ordubashy'}`));
    }
    const body = node('div', 'task-activity-body');
    body.innerHTML = chatViewMarkdown(note.body || '');
    const refs = node('div', 'task-activity-refs');
    for (const ref of note.refs || []) {
      const link = button(ref.label || 'Reference');
      link.disabled = !!ref.unavailable;
      link.onclick = () => { void openReference(ref); };
      refs.append(link);
    }
    detail.append(body);
    if (refs.childElementCount) detail.append(refs);
    row.append(summary, detail);
    row.ontoggle = () => {
      if (current() && row.isConnected) opened[row.open ? 'add' : 'delete'](note.id);
    };
    return row;
  }
  function paint() {
    const {scrollTop} = host;
    list.replaceChildren();
    count.textContent = `${total} ${total === 1 ? 'entry' : 'entries'}`;
    let shown = null;
    for (const note of notes) {
      const day = sjDate(note.created_at);
      if (day !== shown) list.append(node('h5', 'task-activity-date', day ? sjDayLabel(day, {year: 'numeric'}) : 'Undated'));
      shown = day;
      list.append(entry(note));
    }
    older.hidden = !cursor;
    host.scrollTop = scrollTop;
  }
  // A plain load reads again as many pages as are shown; `more` reads one further page.
  async function load(more = false) {
    if (!current() || loading) return;
    loading = true;
    refresh.disabled = older.disabled = true;
    const mine = ++generation, stale = () => !current() || mine !== generation;
    status.textContent = notes.length ? '' : 'Loading activity…';
    try {
      await adapter.revalidate?.();
      if (stale()) return;
      const found = more ? [...notes] : [], wanted = more ? 1 : pages;
      const path = project == null ? '/root' : `/project/${encodeURIComponent(project)}`;
      const scope = project == null ? {scope: 'global'} : {};
      let next = more ? cursor : null, read = 0, result;
      do {
        const args = {...scope, task_id: task.id, notes_limit: 10, ...(next ? {notes_cursor: next} : {})};
        const data = coreData(await conversationRequest(post(`${path}/operations/tasks_get`, args)));
        if (stale()) return;
        result = data.task;
        if (!result) throw Object.assign(new Error('Task unavailable'), {code: 'not_found'});
        found.push(...(result.notes || []));
        read++;
        const previous = next;
        next = result.notes_next_cursor || null;
        if (next === previous) next = null;
      } while (next && read < wanted);
      notes = [...new Map(found.map(note => [note.id, note])).values()]
        .sort((a, b) => (b.created_at || '').localeCompare(a.created_at || '') || b.id.localeCompare(a.id));
      cursor = next;
      pages = more ? pages + read : read;
      total = result.note_count ?? notes.length;
      paint();
      status.textContent = notes.length ? '' : 'No activity yet.';
    } catch (failure) {
      if (stale()) return;
      const gone = CONVERSATION_GONE.includes(failure.code);
      if (gone || failure.code === 'record_moved') {
        clear();
        status.textContent = gone ? 'Activity for this task is unavailable.' : 'This task moved to another project.';
        adapter[gone ? 'onUnavailable' : 'onMoved']?.(failure);
      } else {
        status.textContent = "Couldn't load activity. ";
        const retry = button('Retry');
        retry.onclick = () => { void load(more); };
        status.append(retry);
      }
    } finally {
      if (mine === generation) loading = refresh.disabled = older.disabled = false;
    }
  }
  refresh.onclick = () => { void load(); };
  older.onclick = () => { void load(true); };
  void load();
  return {
    refresh: () => load(),
    dispose() {
      alive = false;
      generation++;
      opening++;
      reader.dispose();
      host.replaceChildren();
    },
  };
}
// `beforeOpen` returning false leaves the reference closed (the chat it came from is gone).
async function taskProgressOpenReference(project, ref, beforeOpen) {
  if (ref.unavailable || await beforeOpen?.() === false) return;
  const {type, id} = ref;
  if (type === 'task') {
    return taskOpenReference({id, ...(project ? {} : {project_id: null}), label: ref.label, task_type: ref.task_type}, project || undefined);
  }
  if (type === 'action') {
    const {action} = coreData(await post('/root/operations/actions_get', {action_id: id}));
    return modal({title: 'Action', stack: true, width: 700, body: `<div class="work-source">${esc(action.text)}</div>`});
  }
  if (type === 'signoff') return sgAttentionNavigate(project || null, id);
  if (type === 'material' && project) return contextOpenItem(project, {type: 'material', id, resource_type: ref.resource_type});
}
