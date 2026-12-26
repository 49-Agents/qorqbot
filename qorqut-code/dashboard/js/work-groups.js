// Work groups are ordinary Tasks: children use parent_id, every other related item a `concerns` relationship.
const workDate = value => sjDateTime(value);
// The root route already supplies Global context; `scope` is sent only by callers whose operation declares it.
async function workCall(project, operation, args = {}, options = {}) {
  const base = project ? `/project/${encodeURIComponent(project)}` : '/root';
  const body = {...args, ...options, idempotency_key: options.idempotency_key || newRequestId()};
  const result = await post(`${base}/operations/${operation}`, body);
  if (result?.status === 'signoff_required') {
    throw Object.assign(new Error('Waiting for approval. Nothing has changed yet, and what you typed is still here.'), {code: 'signoff_required'});
  }
  return coreData(result);
}
// `type` is a resource type (with `id`) or an already built item.
async function workRelatedChips(host, project, type, id, beforeOpen) {
  if (!host) return;
  host.classList.add('work-associations');
  const items = {tasks: 'task', data_tables: 'table', agent_profiles: 'agent', action_logs: 'action', signoffs: 'signoff',
    email_conversations: 'material', context_entities: 'entity', documents: 'material', notes: 'material', uploads: 'material'};
  try {
    return await contextRelatedChips(host, project, typeof type === 'object' ? type : {type: items[type] || type, id}, beforeOpen);
  } catch (_) {
    if (!host.isConnected) return;
    host.replaceChildren(stateBlock('failed', 'Could not load what is related.', {run: () => workRelatedChips(host, project, type, id, beforeOpen)}));
  }
}
function historicalEmailMount(host) {
  const note = elt('p', 'muted', 'This is a historical email reference. Mail is no longer shown in the dashboard, so the conversation cannot be opened here.');
  note.setAttribute('role', 'status');
  host.replaceChildren(note);
}
function historicalEmailOpen(title) {
  modal({title: esc(title || 'Historical email reference'), stack: true, width: 520, body: '<div class="historical-email"></div>',
    onOpen: el => historicalEmailMount(el.querySelector('.historical-email'))});
}
async function workOpenLink(view, link) {
  const {project} = view, {resource_type: type, resource_id: id} = link;
  const current = link.current || link.snapshot_json;
  if (type === 'data_tables') return tablesOpen(project, id);
  if (type === 'documents' && current?.kind === 'data_upload') return tablesOpen(project, id, 'uploads');
  if (type === 'email_conversations' || type === 'email_messages') return historicalEmailOpen(current?.label);
  if (type === 'tasks') return taskOpenReference({id, ...(project ? {} : {project_id: null})}, project || undefined);
  if (type === 'entity') {
    if (/^https?:\/\//.test(current.url || '')) window.open(current.url, '_blank', 'noopener,noreferrer');
    return;
  }
  if (type === 'agent_profiles') return agentProfileOpen(id);
  if (type === 'documents') {
    const {kind, path} = current;
    if (['project_note', 'agent_note', 'journal'].includes(kind)) return agentJournalOpen(id);
    const source = ['context_upload', 'context_dump'].includes(kind);
    if (source && state.scope === 'global') {
      location.hash = `/global/context/library/${encodeURIComponent(id)}`;
      return;
    }
    if (source || path?.startsWith('context/')) {
      state.ctx = source ? `_source/${id}` : path.slice(8);
      goTab('context');
      return;
    }
  }
  try {
    const asset = current.kind === 'asset';
    const route = {documents: asset ? ['assets_get', 'asset_id'] : ['notes_get', 'document_id'],
      signoffs: ['signoffs_get', 'signoff_id'], action_logs: ['actions_get', 'action_id']}[type];
    if (!route) return;
    const [operation, key] = route;
    const read = () => workCall(project, operation, {[key]: id});
    const data = await (type === 'documents' ? workCall(project, 'context_get', {document_id: id}).catch(read) : read());
    const item = data.document || data.action || data.signoff || data.asset;
    if (type === 'signoffs') return sgAttentionNavigate(project, item.id);
    const title = esc(current.label);
    const chips = (el, selector, kind, beforeOpen) => workRelatedChips(el.querySelector(selector), project, kind, id, beforeOpen);
    if (asset) {
      const url = esc(`/api/project/${encodeURIComponent(project)}/asset/${item.path.split('/').map(encodeURIComponent).join('/')}`);
      const media = item.metadata?.media_type || '';
      let preview = '';
      if (/^image\/(png|jpeg|webp|gif|avif)$/.test(media)) preview = `<img class="work-asset-preview" src="${url}" alt="${title}">`;
      else if (/^video\/(mp4|webm|ogg)$/.test(media)) preview = `<video class="work-asset-preview" src="${url}" controls playsinline></video>`;
      modal({title, body: `${preview}<p>${esc(item.metadata?.notes || '')}</p><a href="${url}" target="_blank" rel="noopener noreferrer">Open file</a><div class="work-asset-associations"></div>`,
        onOpen: el => chips(el, '.work-asset-associations', 'uploads')});
      return;
    }
    const {payload, state: status} = item;
    const content = item.body || item.detail || item.summary || item.text
      || [payload?.subject || payload?.title, payload?.body, status].filter(Boolean).join('\n\n') || 'Open this item in its workspace for more details.';
    modal({title, body: `<div class="work-source">${esc(content)}</div><div class="work-source-associations"></div>`,
      onOpen: el => chips(el, '.work-source-associations', type, () => _modal?.close())});
  } catch (error) { view.error(error); }
}
// An unsaved creation form keeps these choices locally; creating writes the source and its relationships together.
function workChooseTasks(project, selected, onChange) {
  const chosen = new Map((selected || []).map(task => [task.id, task]));
  modal({stack: true, title: 'Choose tasks',
    body: '<input class="inp" aria-label="Find tasks" placeholder="Find tasks"><div class="work-association-list"></div><div class="ferr" role="alert" hidden></div>',
    actions: [{label: 'Use selected tasks', primary: true, onClick: close => {
      onChange([...chosen.values()]);
      close();
    }}],
    onOpen: el => {
      const [input, list, problem] = ['input', '.work-association-list', '.ferr'].map(selector => el.querySelector(selector));
      let generation = 0, cursor = null;
      const stateLabel = task => TASK_SPECIAL_TYPES.includes(task.task_type)
        ? [typeof taskTypeLabel === 'function' ? taskTypeLabel(task) : TASK_TYPE_LABELS[task.task_type], customerStateText(task)].filter(Boolean).join(' · ')
        : T_LABEL[task.status] || task.status;
      const choice = task => {
        const row = elt('label', 'work-association-choice');
        const ball = taskTypeIcon(task.task_type) || `<span class="ball ${esc(task.status)}" aria-hidden="true"><span class="core"></span></span>`;
        row.innerHTML = `<input type="checkbox"${chosen.has(task.id) ? ' checked' : ''}>${ball}<span>${esc(task.title)}<small>${esc(stateLabel(task))}</small></span>`;
        row.querySelector('input').onchange = event => event.target.checked ? chosen.set(task.id, task) : chosen.delete(task.id);
        return row;
      };
      async function load(more = false) {
        const mine = ++generation;
        try {
          const data = await workCall(project, 'tasks_list', {search: input.value, include_closed: true, snooze_filter: 'all', limit: 50, ...(more && cursor ? {cursor} : {})});
          const left = project ? state.project !== project : state.scope !== 'global';
          if (!el.isConnected || left || mine !== generation) return;
          if (!more) list.replaceChildren();
          list.querySelector('.work-association-more')?.remove();
          const labels = data.tasks.map(task => list.appendChild(choice(task)).querySelector('small'));
          taskRecordTypesFor(data.tasks, () => labels.forEach((label, i) => { label.textContent = stateLabel(data.tasks[i]); }));
          cursor = data.next_cursor;
          if (cursor) {
            const next = Object.assign(elt('button', 'btn-line btn-sm work-association-more', 'More tasks'), {type: 'button', onclick: () => load(true)});
            list.appendChild(next);
          }
          if (!data.tasks.length && !more) list.innerHTML = '<p class="muted">No matching tasks.</p>';
        } catch (error) {
          problem.hidden = false;
          problem.textContent = uiFailure(error, {load: true});
        }
      }
      input.oninput = () => load();
      load();
    }});
}
// Task, Story, Customer and Email links are scoped references, independent of tags and parents.
async function taskLinkOpen(link) {
  const {task_id: id, project_id, project_slug, label, title, task_type} = link;
  return taskOpenReference({id, project_id: project_id ?? null, project_slug: project_id == null ? null : project_slug, label: label || title, task_type});
}
// The chain-link glyph used for record links.
const TASK_LINK_ICON = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 14 14 10M8 16l-1 1a4 4 0 0 1-6-6l4-4a4 4 0 0 1 6 0M16 8l1-1a4 4 0 0 1 6 6l-4 4a4 4 0 0 1-6 0"/></svg>';
// The Tasks linked to one Task. `controlHost` takes the add control (as an icon) into a section heading;
// `onTask(task)` gets the newest whole Task after a link was added.
async function taskLinksMount(host, project, task, {open = taskLinkOpen, controlHost = null, onTask = null} = {}) {
  if (!host) return;
  const token = host._taskLinks = {};
  host.classList.add('task-links');
  controlHost?.replaceChildren();
  let current = task, items = [], cursor = null;
  const list = elt('span', 'task-link-list'), problem = elt('p', 'ferr task-link-error');
  problem.setAttribute('role', 'alert');
  problem.hidden = true;
  const alive = () => host._taskLinks === token && host.isConnected;
  const button = (className, text, onclick) => Object.assign(elt('button', className, text), {type: 'button', onclick});
  const failed = (error, options) => {
    if (!alive()) return;
    problem.textContent = uiFailure(error, options);
    problem.hidden = false;
  };
  const relate = (scope, source, target, linked) => workCall(scope, 'tasks_update',
    {task_id: source.id, changes: {related_task: {...target, linked}}}, {expected_revision: source.revision});
  const add = button('btn-line btn-sm task-link-add', '', () => taskLinkChoose(current, async target => {
    current = (await relate(project, current, target, true)).task;
    await load();
  }));
  add.innerHTML = TASK_LINK_ICON;
  if (controlHost) {
    add.setAttribute('aria-label', 'Link a task');
    add.title = 'Link a task';
  } else add.append('Link a task');
  // A link is stored on one of its two tasks, so unlinking writes to that one.
  async function unlink(link) {
    const origin = link.link_source;
    const originProject = origin.project_id ? state.projects.find(b => (b.id || b.project_id) === origin.project_id)?.slug : null;
    if (origin.project_id && !originProject) throw new Error('This task is unavailable.');
    const incoming = origin.task_id !== current.id || origin.project_id !== current.project_id;
    const {task_id, project_id} = incoming ? {task_id: current.id, project_id: current.project_id} : link;
    await relate(originProject, {id: origin.task_id, revision: origin.revision}, {task_id, project_id}, false);
    await load();
  }
  function pair(link) {
    const wrap = elt('span', 'task-link-pair');
    const chip = button('chip task-link-chip', '', () => Promise.resolve(open(link)).catch(error => failed(error, {load: true})));
    chip.innerHTML = taskTypeIcon(link.task_type) + esc(link.title) + customerStateChip(link);
    chip.title = `${link.title} · ${link.project_name || 'Global'}`;
    const remove = button('task-link-remove', '×', async () => {
      remove.disabled = true;
      try { await unlink(link); }
      catch (error) {
        failed(error);
        remove.disabled = false;
      }
    });
    remove.setAttribute('aria-label', 'Unlink ' + link.title);
    wrap.append(chip, remove);
    return wrap;
  }
  function present() {
    if (!alive()) return;
    problem.hidden = true;
    list.replaceChildren(...items.map(pair));
    if (cursor) list.append(button('btn-line btn-sm', 'More links', () => load(true).catch(error => failed(error, {load: true}))));
    if (!list.isConnected) host.replaceChildren(list, ...(controlHost ? [] : [add]), problem);
  }
  function take(source, more = false) {
    items = [...(more ? items : []), ...(source.related_tasks || [])];
    cursor = source.related_tasks_next_cursor;
    present();
  }
  async function load(more = false) {
    const data = await workCall(project, 'tasks_get', {task_id: task.id, ...(more && cursor ? {related_cursor: cursor} : {})});
    if (!alive()) return;
    current = data.task;
    take(current, more);
    if (!more) onTask?.(current);
  }
  controlHost?.append(add);
  // A detail response already carries the links; mutation responses may not.
  if (Array.isArray(task.related_tasks)) return take(task);
  try { await load(); }
  catch (_) {
    if (alive()) host.replaceChildren(stateBlock('failed', 'Could not load the linked tasks.', {run: () => taskLinksMount(host, project, task, {open, controlHost, onTask})}));
  }
}
function taskLinkChoose(source, onChoose) {
  const projects = workspaceProjectTree(state.projects || [])
    .map(({project: b}) => `<option value="${esc(b.slug)}" data-id="${esc(b.id || b.project_id)}">${esc(workspaceProjectPath(b))}</option>`);
  modal({stack: true, title: 'Link a Task, Story or Customer',
    body: `<select class="inp" aria-label="Task workspace"><option value="">Global</option>${projects.join('')}</select><input class="inp" aria-label="Find linked task" placeholder="Find a Task, Story or Customer"><div class="task-link-options"></div><p class="ferr" role="alert" hidden></p>`,
    onOpen: el => {
      const [select, search, list, problem] = ['select', 'input', '.task-link-options', '.ferr'].map(selector => el.querySelector(selector));
      select.value = state.projects.find(b => (b.id || b.project_id) === source.project_id)?.slug || '';
      let generation = 0, cursor = null, busy = false;
      const complain = text => {
        problem.textContent = text;
        problem.hidden = false;
      };
      const option = task => {
        const button = Object.assign(elt('button', 'task-link-option'), {type: 'button'});
        button.innerHTML = taskTypeIcon(task.task_type) + esc(task.title) + customerStateChip(task);
        button.onclick = async () => {
          if (busy) return;
          busy = button.disabled = true;
          try {
            await onChoose({task_id: task.id, project_id: task.project_id});
            el.querySelector('.mx')?.click();
          } catch (error) { complain(uiFailure(error)); }
          finally { busy = button.disabled = false; }
        };
        return button;
      };
      async function load(more = false) {
        const mine = ++generation;
        problem.hidden = true;
        try {
          const data = await workCall(select.value || null, 'tasks_list', {search: search.value, include_archived: true, include_closed: true,
            snooze_filter: 'all', limit: 50, ...(more && cursor ? {cursor} : {})});
          if (!el.isConnected || mine !== generation) return;
          if (!more) list.replaceChildren();
          list.querySelector('[data-more]')?.remove();
          list.append(...data.tasks.filter(task => task.id !== source.id || task.project_id !== source.project_id).map(option));
          cursor = data.next_cursor;
          if (cursor) {
            const next = Object.assign(elt('button', 'btn-line btn-sm', 'More'), {type: 'button', onclick: () => load(true)});
            next.dataset.more = '';
            list.append(next);
          }
          if (!list.children.length) list.textContent = 'No matching tasks.';
        } catch (error) {
          if (mine === generation) complain(uiFailure(error, {load: true}));
        }
      }
      select.onchange = () => load();
      search.oninput = () => load();
      load();
      search.focus();
    }});
}
