// Pages of Story, Customer and Email Tasks in an open record (RECORD_RENDERERS, mounted by js/record-workspace.js)
// and readers for their linked Context. `ctx` is the workspace's record context.
// Global reads of relationships and Context name their scope; Task operations never do.
const recordScope = project => project ? {} : {scope: 'global'};
const recordRetry = (box, message, retry) => box.replaceChildren(stateBlock('failed', message, {run: retry}));
const recordIsEmail = other => ['email_conversations', 'email_messages'].includes(other?.resource_type);
function recordSection(title) {
  const section = elt('section', 'record-section'), head = elt('div', 'record-section-head');
  const body = elt('div', 'record-section-body'), tools = elt('span', 'record-section-tools');
  head.append(elt('h4', '', title), tools);
  section.append(head, body);
  return {section, body, tools};
}
recordSection.button = (className, text, onclick) => Object.assign(elt('button', className, text), {type: 'button', onclick});
const recordTaskLink = (ctx, task) => {
  // An explicit null means Global; an omitted scope is the parent Task's.
  const project_id = Object.hasOwn(task, 'project_id') ? task.project_id : ctx.task?.project_id ?? null;
  const {id, title, task_type, status} = task;
  return {task_id: id, project_id, project_slug: project_id == null ? null : ctx.project, title, task_type, status};
};
// The one write path of every panel: revision-checked, keeping the request key for a retry of the same change.
function recordSaver(ctx, {error, latest, setBusy}) {
  let signature = null, key = null, busy = false;
  const show = (text, conflict = false) => {
    error.textContent = text;
    error.hidden = !text;
    latest.hidden = !conflict;
  };
  async function update(changes) {
    const {id, revision} = ctx.task, wanted = JSON.stringify([id, revision, changes]);
    if (signature !== wanted) [signature, key] = [wanted, newRequestId()];
    const result = await workCall(ctx.project, 'tasks_update', {task_id: id, changes}, {expected_revision: revision, idempotency_key: key});
    signature = null;
    return result.task;
  }
  return {
    show,
    // `onWaiting` puts fields back when the change now waits for approval, so it is not sent twice.
    async run(changes, onSaved, onWaiting) {
      if (busy) return false;
      busy = true;
      setBusy(true);
      show('');
      try {
        const fresh = await update(changes);
        if (!ctx.current()) return false;
        ctx.apply(fresh);
        onSaved(fresh);
        return true;
      } catch (failure) {
        if (!ctx.current()) return false;
        const {code} = failure;
        if (code === 'signoff_required') {
          signature = null;
          onWaiting?.();
          show('Waiting for approval. This page changes once it is approved.');
        } else if (code === 'revision_conflict') {
          signature = null;
          show('This was changed elsewhere after you opened it. What you typed is still here.', true);
        } else if (['validation_error', 'forbidden', 'policy_denied', 'not_found'].includes(code)) {
          signature = null;
          show(uiFailure(failure));
        } else show(signature ? 'Could not confirm that this was saved. Saving again is safe.' : uiFailure(failure));
        return false;
      } finally {
        busy = false;
        if (ctx.current()) setBusy(false);
      }
    },
    // Takes the latest revision for the write check while the form keeps what was typed.
    async adoptLatest(adopt) {
      try {
        const {task} = await workCall(ctx.project, 'tasks_get', {task_id: ctx.task.id});
        if (!ctx.current()) return;
        adopt(task);
        ctx.task.revision = task.revision;
        ctx.apply(task, {keepLocal: true});
        show('This is the latest version. What you typed is still here; check it and save again.');
      } catch (failure) {
        if (ctx.current()) show(uiFailure(failure, {load: true}), true);
      }
    },
  };
}
// A child Task in the Focus row presentation. Nothing here pins, snoozes, drags or writes a Task.
function recordChildRow(ctx, task, depth, {expandable, expanded, onToggle}) {
  const row = elt('article', 'record-child-row'), marker = elt('span', 'record-child-marker'), head = elt('span', 'record-child-head');
  const title = task.title || 'Untitled task';
  row.tabIndex = 0;
  row.setAttribute('role', 'group');
  row.setAttribute('aria-label', title);
  row.style.setProperty('--record-depth', String(depth));
  if (expandable) {
    const toggle = recordSection.button('task-subtasks-toggle record-child-toggle', '', event => {
      event.stopPropagation();
      onToggle?.();
    });
    toggle.setAttribute('aria-expanded', String(expanded));
    toggle.setAttribute('aria-label', `${expanded ? 'Collapse' : 'Expand'} subtasks`);
    toggle.innerHTML = taskTypeIcon('story');
    marker.append(toggle);
  } else if (taskShowsState(task)) {
    const status = task.status || 'open', ball = elt('span', `ball ${status}`);
    ball.setAttribute('role', 'img');
    ball.setAttribute('aria-label', `Status: ${T_LABEL[status] || status}`);
    ball.append(elt('span', 'core'));
    marker.append(ball);
  } else marker.innerHTML = taskTypeIcon(task.task_type);
  head.append(elt('strong', 'record-child-title', title));
  const chip = customerStateChip(task);
  if (chip) head.insertAdjacentHTML('beforeend', chip);
  if (task.archived) head.append(elt('span', 'record-child-flag', 'Archived'));
  row.append(marker, head);
  const open = () => Promise.resolve(ctx.openTask(recordTaskLink(ctx, task))).catch(error => say(uiFailure(error, {load: true}), {at: row, error: true}));
  row.onclick = event => { if (!event.target.closest('button')) open(); };
  row.onkeydown = event => {
    if (event.target !== row || !['Enter', ' '].includes(event.key)) return;
    event.preventDefault();
    open();
  };
  return row;
}
// Child Tasks of a Story; only a child Story expands, reading its own children. Collapsing keeps the snapshot.
function recordChildren(box, ctx) {
  let generation = 0, roots = [], rootCursor = null, rootLoaded = false, rootError = '';
  const expanded = new Set(), branches = new Map();
  box.innerHTML = `<div class="record-child-list" role="tree" aria-label="Child tasks"></div>
<p class="muted record-child-status" data-children-loading>Loading child tasks…</p>
<p class="muted" data-children-empty hidden>No child tasks.</p>
<div class="record-actions"><button type="button" class="btn-line btn-sm" data-children-more hidden>More child tasks</button><button type="button" class="btn-line btn-sm" data-children-retry hidden>Retry child tasks</button></div>
<p class="ferr" role="alert" data-children-error hidden></p>`;
  const list = box.querySelector('.record-child-list');
  const [loading, empty, more, retry, error] = ['loading', 'empty', 'more', 'retry', 'error'].map(name => box.querySelector(`[data-children-${name}]`));
  const branchOf = id => {
    if (!branches.has(id)) branches.set(id, {loaded: false, loading: false, error: '', items: [], cursor: null, gen: 0});
    return branches.get(id);
  };
  const read = (parent, cursor) => workCall(ctx.project, 'tasks_list', {parent_id: parent, include_closed: true, include_archived: true,
    snooze_filter: 'all', limit: 25, ...(cursor ? {cursor} : {})});
  const appendUnique = (into, tasks) => {
    const seen = new Set(into.map(task => String(task.id)));
    for (const task of tasks || []) {
      if (!task?.id || seen.has(String(task.id))) continue;
      seen.add(String(task.id));
      into.push(task);
    }
  };
  const note = (className, text) => elt('p', className, text);
  function paint() {
    list.replaceChildren();
    for (const task of roots) paintTask(list, task, 0);
    loading.hidden = rootLoaded || !!rootError;
    empty.hidden = !rootLoaded || !!roots.length;
    more.hidden = !rootCursor;
    retry.hidden = error.hidden = !rootError;
    error.textContent = rootError;
  }
  function paintTask(container, task, depth) {
    const expandable = task.task_type === 'story', opened = expandable && expanded.has(task.id);
    container.append(recordChildRow(ctx, task, depth, {expandable, expanded: opened, onToggle: () => toggle(task)}));
    if (!opened) return;
    const branch = branchOf(task.id), tree = elt('div', 'record-child-branch');
    const button = (text, next) => recordSection.button('btn-line btn-sm record-child-more', text, () => loadBranch(task, next));
    container.append(tree);
    if (branch.error) {
      const failure = note('ferr', branch.error);
      failure.setAttribute('role', 'alert');
      tree.append(failure, button('Retry child tasks', false));
      return;
    }
    for (const child of branch.items) paintTask(tree, child, depth + 1);
    if (branch.loading && !branch.loaded) tree.append(note('muted record-child-status', 'Loading child tasks…'));
    if (branch.cursor) tree.append(button('More child tasks', true));
  }
  function toggle(task) {
    if (expanded.delete(task.id)) return paint();
    expanded.add(task.id);
    paint();
    const branch = branchOf(task.id);
    if (!branch.loaded && !branch.loading) void loadBranch(task, false);
  }
  async function loadBranch(task, next) {
    if (!expanded.has(task.id)) return;
    const branch = branchOf(task.id), mine = ++branch.gen;
    const stale = () => mine !== branch.gen || !ctx.current();
    if (!next) branch.error = '';
    branch.loading = true;
    paint();
    try {
      const data = await read(task.id, next ? branch.cursor : null);
      if (stale() || !expanded.has(task.id)) return;
      if (!next) branch.items = [];
      appendUnique(branch.items, data.tasks);
      Object.assign(branch, {cursor: data.next_cursor || null, loaded: true, error: ''});
    } catch (failure) {
      if (stale()) return;
      branch.error = uiFailure(failure, {load: true});
    } finally {
      if (mine === branch.gen) {
        branch.loading = false;
        if (ctx.current()) paint();
      }
    }
  }
  // After a refresh, expanded Stories read their children again; vanished ones are forgotten.
  async function restoreExpanded(tasks) {
    const seen = new Set();
    const walk = async rows => {
      for (const task of rows) {
        seen.add(String(task.id));
        if (task.task_type !== 'story' || !expanded.has(task.id)) continue;
        const branch = branchOf(task.id);
        if (!branch.loaded && !branch.loading) await loadBranch(task, false);
        await walk(branch.items);
      }
    };
    await walk(tasks);
    for (const id of [...expanded]) if (!seen.has(id)) expanded.delete(id);
  }
  async function loadRoot(next = false) {
    const mine = ++generation, stale = () => mine !== generation || !ctx.current();
    rootError = '';
    if (!next) {
      roots = [];
      rootCursor = null;
      rootLoaded = false;
      branches.clear();
    }
    paint();
    try {
      const data = await read(ctx.task.id, next ? rootCursor : null);
      if (stale()) return;
      appendUnique(roots, data.tasks);
      rootCursor = data.next_cursor || null;
      rootLoaded = true;
      paint();
      if (!next) await restoreExpanded(roots);
    } catch (failure) {
      if (stale()) return;
      rootError = uiFailure(failure, {load: true});
      paint();
    }
  }
  more.onclick = () => loadRoot(true);
  retry.onclick = () => loadRoot(false);
  loadRoot(false);
  return {refresh: () => loadRoot(false), dispose() {
    generation++;
    for (const branch of branches.values()) branch.gen++;
  }};
}
// The `related_task` list carries its own revision for adding links, so it is re-read after a save here.
function recordTaskLinks(section, ctx) {
  const mount = () => {
    const {id, project_id, revision} = ctx.task;
    return taskLinksMount(section.body, ctx.project, {id, project_id: project_id ?? null, revision}, {open: link => ctx.openTask(link), controlHost: section.tools});
  };
  mount();
  return {refresh: mount, dispose() {
    section.body._taskLinks = null;
    section.tools.replaceChildren();
  }};
}
// Historical email labels (read-only) and Context material are `concerns` relationships, in this Task's scope.
function recordRelated(box, ctx, kind) {
  const email = kind === 'email';
  let generation = 0, cursor = null, edges = [];
  box.innerHTML = `<div class="record-link-list"></div><p class="muted" data-related-empty hidden>${email ? 'No historical email references.' : 'No linked Context.'}</p>
<div class="record-actions">${email ? '' : '<button type="button" class="btn-line btn-sm" data-related-add>Link Context</button>'}<button type="button" class="btn-line btn-sm" data-related-more hidden>More links</button></div><p class="ferr" role="alert" data-related-error hidden></p>`;
  const [list, empty, more, error, add] = ['.record-link-list', '[data-related-empty]', '[data-related-more]', '[data-related-error]', '[data-related-add]'].map(selector => box.querySelector(selector));
  const item = () => ({type: 'task', id: ctx.task.id});
  const matches = other => other && other.type !== 'task' && (email ? recordIsEmail(other) : !recordIsEmail(other) && other.type !== 'agent');
  function linkRow(edge, other) {
    const row = elt('div', 'record-link');
    const open = recordSection.button('btn-line btn-sm record-link-open', other.label || 'Unavailable', () => {
      // A callback that returns nothing must not fall through to a modal, so presence picks the route.
      const routed = ctx.openRelated ? ctx.openRelated(other) : email ? historicalEmailOpen(other.label) : recordOpenContext(ctx, other);
      return Promise.resolve(routed).catch(failure => say(uiFailure(failure, {load: true}), {at: row, error: true}));
    });
    let key = null;
    const remove = recordSection.button('btn-sm record-link-remove', 'Unlink', async () => {
      remove.disabled = true;
      key ||= newRequestId();
      try {
        await workCall(ctx.project, 'relationships_remove', {relationship_id: edge.id, ...recordScope(ctx.project)}, {expected_revision: edge.revision, idempotency_key: key});
        if (ctx.current()) load();
      } catch (failure) {
        remove.disabled = false;
        error.textContent = uiFailure(failure);
        error.hidden = false;
      }
    });
    remove.setAttribute('aria-label', `Unlink ${other.label || 'item'}`);
    row.append(open, elt('span', 'muted', email ? 'Historical email' : contextItemType(other)), remove);
    return row;
  }
  function present() {
    list.replaceChildren();
    for (const edge of edges) {
      const other = edge.source?.type === 'task' && edge.source.id === ctx.task.id ? edge.target_item : edge.source_item;
      if (matches(other)) list.append(linkRow(edge, other));
    }
    empty.hidden = !!list.children.length;
  }
  async function load(next = false) {
    const mine = ++generation, stale = () => mine !== generation || !ctx.current();
    try {
      let pages = 0, last = next ? cursor : null;
      const found = next ? [...edges] : [];
      do {
        const page = await workCall(ctx.project, 'relationships_list', {item: item(), role: 'concerns', direction: 'both', include_archived: false, limit: 50,
          ...(last ? {cursor: last} : {}), ...recordScope(ctx.project)});
        if (stale()) return;
        found.push(...page.items);
        last = page.next_cursor || null;
      } while (last && ++pages < 4);
      edges = found;
      cursor = last;
      error.hidden = true;
      more.hidden = !cursor;
      present();
    } catch (failure) {
      if (!stale()) recordRetry(list, uiFailure(failure, {load: true}), () => load());
    }
  }
  // The new edge runs from the linked item to this Task, like every resource-to-Task link.
  let signature = null, requestKey = null;
  async function link(source) {
    const args = {source, target: item(), role: 'concerns', ...recordScope(ctx.project)};
    const wanted = JSON.stringify(args);
    if (signature !== wanted) [signature, requestKey] = [wanted, newRequestId()];
    await workCall(ctx.project, 'relationships_create', args, {idempotency_key: requestKey});
    signature = null;
    if (ctx.current()) load();
  }
  if (add) add.onclick = () => recordPickContext(ctx, link);
  more.onclick = () => load(true);
  load();
  return {refresh: () => load(), dispose() { generation++; }};
}
function recordContextModal(title, body, onOpen) {
  modal({stack: true, width: 760, title: esc(title), body, onOpen, actions: []});
}
async function recordOpenContext(ctx, other, options = {}) {
  if (recordIsEmail(other)) return historicalEmailOpen(other.label);
  const title = other.label || 'Context', host = options.host || null;
  const mounted = () => ({dirty: () => false, dispose() { host.replaceChildren(); }});
  const unavailable = (message = 'This item is unavailable. It may have been removed, or you may not have access to it.') => {
    if (!host) return recordContextModal(title, `<p class="muted" role="status" data-record-unavailable>${esc(message)}</p>`);
    const note = elt('p', 'muted', message);
    note.dataset.recordUnavailable = '';
    host.replaceChildren(note);
    options.onUnavailable?.();
    return mounted();
  };
  let item;
  try {
    ({item} = await workCall(ctx.project, 'context_items_get', {item: {type: other.type, id: other.id}, ...recordScope(ctx.project)}));
  } catch (failure) {
    if (!ctx.current()) return;
    if (['not_found', 'forbidden', 'policy_denied'].includes(failure.code)) return unavailable();
    throw failure;
  }
  if (!ctx.current()) return;
  if (!item) return unavailable();
  // Shows `paint(box)` in the caller's host, else in a modal.
  const show = (className, paint, heading = title) => {
    if (!host) return recordContextModal(heading, `<div class="${className}"></div>`, el => paint(el.querySelector(`.${className}`)));
    const box = elt('div', className);
    host.replaceChildren(box);
    paint(box);
    return mounted();
  };
  const type = item.type || other.type;
  if ((item.resource_type || other.resource_type) === 'documents' || ['document', 'material', 'topic'].includes(type)) {
    if (['context_upload', 'context_dump'].includes(item.kind || item.subtype || '') && typeof srcMountSource === 'function') {
      const scope = ctx.project ? {kind: 'project', id: ctx.project} : {kind: 'root'};
      return show('record-context-source', box => srcMountSource(box, scope, other.id, {live: () => box.isConnected}));
    }
    return recordOpenDocument(ctx, other, item, options);
  }
  if (['person', 'entity'].includes(type)) {
    return show('record-context-detail', box => {
      const {role, org, about, summary, email, phone, url} = item;
      box.append(elt('p', '', [role, org, about, summary, email, phone].filter(Boolean).join(' · ') || 'No further detail is recorded.'));
      if (!/^https?:\/\//.test(url || '')) return;
      box.append(Object.assign(elt('a', '', 'Open link'), {href: url, target: '_blank', rel: 'noopener noreferrer'}));
    }, item.label || title);
  }
  if (!host && ctx.project && typeof contextOpenItem === 'function') return contextOpenItem(ctx.project, other, ctx.beforeNavigate);
  return unavailable('This kind of Context cannot be opened from here.');
}
// Notes are read whole; other documents in bounded chunks bound to one scope, document and content version.
// `options`: host, alive(), onUnavailable(), initial (an already read first envelope).
function recordOpenDocument(ctx, other, item, options = {}) {
  const note = ['project_note', 'agent_note', 'journal', 'global_note', 'project_owned_note'].includes(item.kind || '');
  let generation = 0;
  function mount(box) {
    const alive = () => box.isConnected && (options.alive ? options.alive() : ctx.current());
    const message = (text, mark) => {
      const line = elt('p', 'muted', text);
      line.dataset[mark] = '';
      box.replaceChildren(line);
    };
    const unavailable = () => {
      message('This item is unavailable. It may have been removed, or you may not have access to it.', 'recordUnavailable');
      if (options.host) options.onUnavailable?.();
    };
    const conflict = () => {
      message('This document changed while you were reading, so the rest cannot be joined to what is shown. ', 'recordChanged');
      box.append(recordSection.button('btn-line btn-sm', 'Read from the start', () => read(false)));
    };
    let text = '', loaded = 0, hash = null, initial = options.initial || null;
    async function read(more, cursor) {
      const mine = ++generation, stale = () => mine !== generation || !alive();
      if (more) box.querySelector('[data-record-more]')?.setAttribute('disabled', '');
      else {
        box.textContent = 'Loading…';
        text = '';
        loaded = 0;
        hash = null;
      }
      let data;
      try {
        // A supplied first envelope is used once; continuations go through the bounded reader.
        const supplied = !more && initial;
        initial = null;
        data = supplied || (note ? await workCall(ctx.project, 'notes_get', {document_id: other.id})
          : await workCall(ctx.project, 'context_get', {document_id: other.id, scope: ctx.project ? 'project' : 'shared', ...(more ? {cursor} : {})}));
      } catch (failure) {
        if (stale()) return;
        if (['not_found', 'forbidden', 'policy_denied'].includes(failure.code)) return unavailable();
        if (more && failure.code === 'validation_error') return conflict();
        if (options.host && (typeof accessLost === 'function' && accessLost(failure) || typeof sourceGone === 'function' && sourceGone(failure))) return unavailable();
        return recordRetry(box, uiFailure(failure, {load: true}), () => read(more, cursor));
      }
      if (stale()) return;
      const doc = data.document || data.note || null;
      if (!doc) return unavailable();
      if (more && (doc.id !== other.id || doc.character_offset !== loaded || hash && doc.content_hash && doc.content_hash !== hash)) return conflict();
      const part = doc.body ?? doc.text ?? '';
      text += part;
      loaded += Array.from(part).length;
      hash ||= doc.content_hash || null;
      box.replaceChildren(elt('div', 'work-source', text));
      if (note || data.complete !== false && !data.next_cursor) {
        const end = elt('p', 'muted small', 'End of document.');
        end.dataset.recordComplete = '';
        box.append(end);
        return;
      }
      const next = recordSection.button('btn-line btn-sm', 'Read more', () => read(true, data.next_cursor));
      next.dataset.recordMore = '';
      box.append(elt('p', 'muted small', 'Showing the first part of this document.'), next);
    }
    read(false);
    return () => read(false);
  }
  const {host} = options;
  if (!host) {
    return recordContextModal(other.label || item.label || 'Context', '<div class="record-context-document" aria-live="polite">Loading…</div>',
      el => { mount(el.querySelector('.record-context-document')); });
  }
  const box = elt('div', 'record-context-document');
  box.setAttribute('aria-live', 'polite');
  host.replaceChildren(box);
  const onShow = mount(box);
  return {dirty: () => false, onShow, dispose() {
    generation++;
    host.replaceChildren();
  }};
}
function recordPickContext(ctx, onChoose) {
  const types = ['Person', 'Topic', 'Material', 'Entity'].map(label => `<option value="${label.toLowerCase()}">${label}</option>`);
  modal({stack: true, title: 'Link existing Context',
    body: `<select class="inp" aria-label="Context type">${types.join('')}</select><input class="inp" type="search" aria-label="Find Context" placeholder="Search Context…"><div class="work-association-list"></div><p class="ferr" role="alert" hidden></p>`,
    onOpen: el => {
      const [type, input, list, error] = ['select', 'input', '.work-association-list', '.ferr'].map(selector => el.querySelector(selector));
      let generation = 0, busy = false, timer;
      const complain = text => {
        error.textContent = text;
        error.hidden = false;
      };
      const option = found => {
        const button = recordSection.button('record-pick-option', found.label || 'Untitled', async () => {
          if (busy) return;
          busy = button.disabled = true;
          try {
            await onChoose({type: found.type, id: found.id});
            el.querySelector('.mx')?.click();
          } catch (failure) { complain(uiFailure(failure)); }
          finally { busy = button.disabled = false; }
        });
        return button;
      };
      const load = async () => {
        const mine = ++generation, stale = () => !el.isConnected || mine !== generation;
        error.hidden = true;
        try {
          const query = input.value.trim();
          const data = await workCall(ctx.project, 'context_items_list', {type: type.value, limit: 50, ...(query ? {query} : {}), ...recordScope(ctx.project)});
          if (stale()) return;
          list.replaceChildren(...(data.items || []).filter(other => !recordIsEmail(other)).map(option));
          if (!list.children.length) list.textContent = 'No matching Context.';
        } catch (failure) {
          if (!stale()) complain(uiFailure(failure, {load: true}));
        }
      };
      input.oninput = () => {
        clearTimeout(timer);
        timer = setTimeout(load, 200);
      };
      type.onchange = load;
      load();
    }});
}
// Signoffs or Actions of the Story and its descendants: one canonical recursive read, never a narrower fallback.
// A complete empty answer hides the section; a failure keeps it and says so.
function recordAssociated(section, box, ctx, type) {
  const signoff = type === 'signoff', label = signoff ? 'Signoff' : 'Action', noun = `${label.toLowerCase()}s`;
  let generation = 0, cursor = null, items = [], loaded = false;
  box.innerHTML = `<p class="muted" data-associated-loading>Loading ${noun}…</p><div class="record-link-list"></div>
<div class="record-actions"><button type="button" class="btn-line btn-sm" data-associated-more hidden>More ${noun}</button><button type="button" class="btn-line btn-sm" data-associated-retry hidden>Retry ${noun}</button></div>
<p class="ferr" role="alert" data-associated-error hidden></p>`;
  const list = box.querySelector('.record-link-list');
  const [loading, more, retry, error] = ['loading', 'more', 'retry', 'error'].map(name => box.querySelector(`[data-associated-${name}]`));
  const identity = item => [item.type, item.project_id ?? 'global', item.id].join(':');
  function linkRow(item) {
    const row = elt('div', 'record-link');
    const open = recordSection.button('btn-line btn-sm record-link-open', item.label || 'Unavailable', () => {
      // An item without its own scope is in the Story's.
      const other = {...item, resource_type: signoff ? 'signoffs' : 'action_logs', project_id: Object.hasOwn(item, 'project_id') ? item.project_id : ctx.task.project_id ?? null};
      const routed = ctx.openRelated ? ctx.openRelated(other) : typeof taskProgressOpenReference === 'function' ? taskProgressOpenReference(ctx.project, other) : null;
      return Promise.resolve(routed).catch(failure => say(uiFailure(failure, {load: true}), {at: row, error: true}));
    });
    row.append(open, elt('span', 'muted', [label, item.state].filter(Boolean).join(' · ')));
    return row;
  }
  async function load(next = false) {
    const mine = ++generation, stale = () => mine !== generation || !ctx.current();
    if (!next) {
      loading.hidden = false;
      retry.hidden = true;
    }
    try {
      const data = await workCall(ctx.project, 'tasks_associated_records', {task_id: ctx.task.id, record_type: type, include_descendants: true,
        limit: 50, ...(next && cursor ? {cursor} : {})});
      if (stale()) return;
      const found = new Map((next ? items : []).map(item => [identity(item), item]));
      for (const item of data.items || []) {
        const key = identity(item); // a null entry fails the read
        if (item?.id && !found.has(key)) found.set(key, item);
      }
      items = [...found.values()];
      cursor = data.next_cursor || null;
      loaded = true;
      list.replaceChildren(...items.map(linkRow));
      loading.hidden = error.hidden = retry.hidden = true;
      more.hidden = !cursor;
      section.hidden = loaded && !cursor && !items.length;
    } catch (failure) {
      if (stale()) return;
      section.hidden = false;
      loading.hidden = true;
      error.textContent = uiFailure(failure, {load: true});
      error.hidden = retry.hidden = false;
      more.hidden = !cursor;
    }
  }
  more.onclick = () => load(true);
  retry.onclick = () => load(false);
  load(false);
  return {refresh: () => load(false), dispose() { generation++; }};
}
// Recent activity, newest first. A row shows month and day only when the date changes from the row above, and a year
// only when that differs too (on the first row: when it is not the current year). Dates are installation time.
function recordActivity(box, ctx) {
  let generation = 0, cursor = null;
  const notes = new Map();
  box.innerHTML = '<ol class="record-activity" aria-label="Recent activity"></ol><p class="muted" data-activity-empty hidden>No activity yet.</p><div class="record-actions"><button type="button" class="btn-line btn-sm" data-activity-older hidden>Older activity</button><button type="button" class="btn-line btn-sm" data-activity-refresh>Refresh activity</button></div><p class="ferr" role="alert" data-activity-error hidden></p>';
  const list = box.querySelector('.record-activity');
  const [empty, older, refresh, error] = ['empty', 'older', 'refresh', 'error'].map(name => box.querySelector(`[data-activity-${name}]`));
  function actor(note) {
    if (note.entry_kind === 'system') return {name: 'Activity', html: T_VIEW_ICON.activity};
    const name = conversationPersonName(note), id = note.created_by || note.actor_id;
    if (!id && !note.author_kind && !note.is_owner) return {name, html: T_VIEW_ICON.activity};
    const profile = typeof globalAgentProfile === 'function' ? globalAgentProfile(id) : null;
    const kind = note.is_owner || note.author_kind === 'human' ? 'founder' : 'agent';
    return {name, html: identityAvatar(kind, name, {...profile, ...note.presentation, agent_id: id}, name)};
  }
  function entry(note, day, previous) {
    const {name, html} = actor(note);
    const item = elt('li', `record-activity-entry${note.entry_kind === 'system' ? ' record-activity-system' : ''}`);
    const avatar = elt('span', 'record-activity-avatar'), main = elt('div', 'record-activity-main'), head = elt('div', 'record-activity-head');
    const time = elt('time', 'record-activity-stamp');
    avatar.setAttribute('aria-hidden', 'true');
    avatar.innerHTML = html;
    head.append(elt('strong', 'record-activity-actor', name));
    if (note.title && note.title !== 'Message') head.append(elt('span', 'record-activity-title', note.title));
    main.append(head, elt('div', 'record-activity-body', note.body || ''));
    if (note.created_at) {
      time.dateTime = note.created_at;
      time.title = workDate(note.created_at);
    }
    if (day && day.date !== previous?.date) {
      const [year, month, date] = day.date.split('-').map(Number);
      const dated = previous ? year !== Number(previous.date.slice(0, 4)) : year !== Number(sjToday().slice(0, 4));
      const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
      time.append(elt('span', 'record-activity-date', `${months[month - 1]} ${date}${dated ? `, ${year}` : ''}`));
    }
    if (day?.time) time.append(elt('span', 'record-activity-clock', day.time));
    item.append(avatar, main, time);
    return item;
  }
  function present() {
    const rows = [...notes.values()].sort((a, b) => a.sequence != null && b.sequence != null ? b.sequence - a.sequence
      : String(b.created_at || '').localeCompare(String(a.created_at || '')));
    let previous = null;
    list.replaceChildren(...rows.map(note => {
      const day = typeof sjParts === 'function' ? sjParts(note.created_at) : null;
      const item = entry(note, day, previous);
      previous = day || previous;
      return item;
    }));
    empty.hidden = !!rows.length;
  }
  async function load(next = false) {
    const mine = ++generation, stale = () => mine !== generation || !ctx.current();
    error.hidden = true;
    try {
      const data = await workCall(ctx.project, 'tasks_thread_get', {task_id: ctx.task.id, limit: 20, ...(next && cursor ? {cursor} : {})});
      if (stale()) return;
      if (!next) notes.clear();
      for (const note of data.notes || []) notes.set(note.id, note);
      cursor = data.next_cursor || null;
      older.hidden = !cursor;
      present();
    } catch (failure) {
      if (stale()) return;
      error.textContent = uiFailure(failure, {load: true});
      error.hidden = false;
    }
  }
  older.onclick = () => load(true);
  refresh.onclick = () => load();
  load();
  return {refresh: () => load(), dispose() { generation++; }};
}
// Type editor of a Story or Customer dashboard (`ctx.typeEditor`), limited to its base type; values the chosen type
// does not draw are listed read-only. Hidden when there is neither a choice nor a value.
function recordTypeSection(ctx) {
  const section = elt('section', 'record-section record-type-section');
  let shown = null, editor = null, commit = null;
  const based = task => typeof taskRecordTypes !== 'undefined' && taskRecordTypes.some(item => item.based_on === (task.task_type || 'task'));
  const dirty = () => !!editor?.dirty();
  const release = () => {
    editor?.dispose?.();
    editor = null;
  };
  function paint(task = ctx.task) {
    release();
    commit = null;
    shown = task;
    const choosable = based(task);
    section.hidden = !task.record_type && !choosable;
    if (section.hidden) return section.replaceChildren();
    const values = (task.record_type ? taskFieldsLeftOver(task) : []).map(([id, value]) => `<dt>${esc(id)}</dt><dd>${esc(String(value))}${taskContextLink(value)}</dd>`);
    const leftover = values.length ? `<dl class="record-type-leftover" aria-label="Other values">${values.join('')}</dl>` : '';
    if (!choosable) {
      section.hidden = !leftover;
      section.innerHTML = leftover;
      return;
    }
    section.innerHTML = `<div class="task-type-detail">${taskTypeFields(task, {sameBase: true})}${efActionsHtml({save: 'data-record-type-save', discard: 'data-record-type-discard'})}</div>
${leftover}
<div class="record-actions"><button type="button" class="btn-line btn-sm" data-record-type-latest hidden>Load the latest</button></div><p class="ferr" role="alert" data-record-type-error hidden></p>`;
    const box = section.querySelector('.task-type-detail'), latest = section.querySelector('[data-record-type-latest]');
    const own = editor = taskTypeMount(box, ctx.project, task, {saved: true, sameBase: true});
    const saver = recordSaver(ctx, {error: section.querySelector('[data-record-type-error]'), latest,
      setBusy: busy => { for (const control of section.querySelectorAll('input,select,button')) control.disabled = busy; }});
    const discard = () => {
      saver.show('');
      own.reset();
      actions.sync();
    };
    commit = async () => {
      const changes = taskTypeChanges(shown, own.values());
      if (Object.keys(changes).length) return saver.run(changes, () => {
        paint();
        ctx.typeShown?.();
      }, discard);
      saver.show('There are no type changes to save.');
      return true;
    };
    const actions = efActions(box.querySelector('.ef-actions'), {isDirty: dirty, onSave: commit, onDiscard: discard});
    latest.onclick = () => saver.adoptLatest(fresh => adopt(fresh, {force: true}));
    efMount(box, {onChange: () => actions.sync(), onEscape: discard});
    box.addEventListener('change', () => actions.sync());
    actions.sync();
  }
  // A newer snapshot redraws the section unless it holds unsaved edits.
  function adopt(fresh, {force = false} = {}) {
    if (!('record_type' in fresh || 'fields' in fresh) || dirty() && !force) return;
    paint({...shown, ...fresh});
    ctx.typeShown?.();
  }
  paint();
  if (typeof taskRecordTypesLoad === 'function') taskRecordTypesLoad().then(() => {
    if (!ctx.current()) return;
    if (!dirty()) paint(shown);
    ctx.typeShown?.();
  });
  return {section, dirty, adopt, save: async () => !dirty() || await commit(), dispose: release};
}
function recordStoryMount(el, ctx) {
  const parts = {};
  const overview = elt('section', 'record-section record-story-overview');
  overview.innerHTML = `<div class="record-section-head"><h4>Overview</h4><span class="record-section-tools"></span></div>
<textarea class="editable-field" data-story-overview aria-label="Story overview" rows="3" maxlength="20000" placeholder="No overview yet."></textarea>
${efActionsHtml({save: 'data-story-save', discard: 'data-story-discard'})}
<div class="record-actions"><button type="button" class="btn-line btn-sm" data-story-latest hidden>Load the latest</button></div>
<p class="ferr" role="alert" data-story-error hidden></p>`;
  const [field, latest, error] = ['overview', 'latest', 'error'].map(name => overview.querySelector(`[data-story-${name}]`));
  let base = ctx.task.overview || '';
  const changed = () => field.value !== base;
  const wrapped = efField(field, {onChange: () => actions.sync(), onEscape: () => discard()});
  field.value = wrapped.saved = base;
  wrapped.grow();
  const saver = recordSaver(ctx, {error, latest, setBusy: busy => actions.busy(busy)});
  const discard = () => {
    saver.show('');
    wrapped.reset();
    actions.sync();
  };
  async function save() {
    if (!changed()) {
      saver.show('The overview has no changes to save.');
      return true;
    }
    const value = field.value;
    const saved = await saver.run({overview: value}, () => {
      base = value;
      parts.links?.refresh();
      parts.activity?.refresh();
    }, discard);
    if (saved) {
      wrapped.set(base);
      actions.sync();
    }
    return saved;
  }
  const actions = efActions(overview.querySelector('.ef-actions'), {isDirty: changed, onSave: () => { void save(); }, onDiscard: discard});
  const adopt = fresh => {
    if (!('overview' in fresh)) return;
    const keepTyped = changed();
    base = fresh.overview || '';
    wrapped.set(base, {keepTyped});
    actions.sync();
  };
  latest.onclick = () => saver.adoptLatest(adopt);
  const [children, links, signoffs, actionList, emails, activity] = ['Child tasks', 'Linked tasks', 'Signoffs', 'Actions', 'Historical email references', 'Recent activity'].map(recordSection);
  const type = ctx.typeEditor ? recordTypeSection(ctx) : null;
  el.replaceChildren(overview, ...(type ? [type.section] : []), ...[children, links, signoffs, actionList, emails, activity].map(part => part.section));
  if (type) parts.type = type;
  Object.assign(parts, {
    children: recordChildren(children.body, ctx),
    links: recordTaskLinks(links, ctx),
    signoffs: recordAssociated(signoffs.section, signoffs.body, ctx, 'signoff'),
    actions: recordAssociated(actionList.section, actionList.body, ctx, 'action'),
    emails: recordRelated(emails.body, ctx, 'email'),
    activity: recordActivity(activity.body, ctx),
  });
  const dirty = () => changed() || !!type?.dirty();
  return {
    dirty, hasUnsaved: dirty,
    // Saves all that `dirty` counts, so leaving afterwards drops no record type edit.
    save: async () => (!changed() || await save()) && (!type || await type.save()),
    adopt(fresh) {
      adopt(fresh);
      type?.adopt(fresh);
    },
    onShow() {
      for (const name of ['children', 'links', 'signoffs', 'actions', 'emails', 'activity']) parts[name].refresh();
    },
    dispose() { for (const part of Object.values(parts)) part.dispose(); },
  };
}
function recordCustomerMount(el, ctx) {
  const {task} = ctx, parts = {};
  const form = elt('section', 'record-section');
  form.innerHTML = `<h4 class="ef-section-title">Customer</h4><p class="record-archived" data-customer-archived hidden>Archived</p>
<div class="ef-stack"><label class="ef-label">Name<input class="editable-field ef-title" data-customer-name maxlength="1000" autocomplete="off" value="${esc(task.title || '')}"></label>
${customerFieldsHtml(task)}
<label class="ef-label">Summary<textarea class="editable-field" data-customer-summary rows="3" maxlength="20000">${esc(task.overview || '')}</textarea></label></div>
${efActionsHtml({save: 'data-customer-save', discard: 'data-customer-discard'})}
<div class="record-actions"><button type="button" class="btn-line btn-sm" data-customer-archive></button><button type="button" class="btn-line btn-sm" data-customer-latest hidden>Load the latest</button></div><p class="ferr" role="alert" data-customer-error hidden></p>`;
  const fields = form.querySelector('[data-task-customer]');
  fields.hidden = false;
  const [nameBox, summaryBox, kindBox, stateBox, archive, archivedNote, latest, error] = ['name', 'summary', 'kind', 'state', 'archive', 'archived', 'latest', 'error']
    .map(name => form.querySelector(`[data-customer-${name}]`));
  const profileKeys = [...CUSTOMER_PROFILE_FIELDS.map(([key]) => key), 'notes'];
  const profileBox = key => fields.querySelector(key === 'notes' ? '[data-customer-notes]' : `[data-customer-profile="${key}"]`);
  // Each plain field: its control and how its value compares with the saved one.
  const plain = {title: [nameBox, value => value.trim()], overview: [summaryBox, value => value], customer_kind: [kindBox, value => value], customer_state: [stateBox, customerNormalizeState]};
  const touched = key => plain[key][1](plain[key][0].value) !== base[key];
  const savedForm = source => ({title: source.title || '', overview: source.overview || '', customer_kind: source.customer_kind || 'person', customer_state: source.customer_state || '',
    customer_profile: Object.fromEntries(profileKeys.map(key => [key, source.customer_profile?.[key] || '']))});
  let base = savedForm(task);
  const states = customerStatesMount(fields, ctx.project);
  const stateButton = recordSection.button('btn-line btn-sm ef-inline-btn', 'Set state');
  stateButton.dataset.customerSaveState = '';
  stateBox.after(stateButton);
  const paintArchive = () => {
    archivedNote.hidden = !ctx.task.archived;
    archive.textContent = ctx.task.archived ? 'Unarchive' : 'Archive';
  };
  paintArchive();
  // The state keeps its own "Set state" button; one Save / Discard pair serves the other fields.
  const detailFields = () => [[nameBox, base.title], [summaryBox, base.overview], ...profileKeys.map(key => [profileBox(key), base.customer_profile[key]])];
  const settle = () => {
    for (const [box, value] of [...detailFields(), [stateBox, base.customer_state]]) {
      const field = box._ef;
      field.saved = value;
      if (box.ownerDocument.activeElement !== box && !field.dirty()) field.rest();
      field.grow();
    }
  };
  const saver = recordSaver(ctx, {error, latest, setBusy: busy => { for (const control of form.querySelectorAll('input,textarea,select,button')) control.disabled = busy; }});
  const changes = () => {
    const found = {};
    if (touched('title')) found.title = nameBox.value.trim();
    if (touched('customer_kind')) found.customer_kind = kindBox.value;
    const profile = customerFieldsRead(fields).customer_profile;
    if (Object.keys(profile).some(key => profile[key] !== base.customer_profile[key])) found.customer_profile = profile;
    if (touched('overview')) found.overview = summaryBox.value;
    return found;
  };
  const hasChanges = () => Object.keys(changes()).length > 0;
  const refresh = () => {
    parts.links?.refresh();
    parts.activity?.refresh();
  };
  const discard = () => {
    saver.show('');
    for (const key of ['title', 'overview', 'customer_kind']) plain[key][0].value = base[key];
    for (const key of profileKeys) profileBox(key).value = base.customer_profile[key];
    for (const [box] of detailFields()) if (box.ownerDocument.activeElement === box) box.blur();
    settle();
    actions.sync();
  };
  // Saving details never carries the state, and saving the state never carries the details.
  const saveDetails = () => {
    const sent = changes();
    if (!Object.keys(sent).length) return saver.show('There are no detail changes to save.');
    if ('title' in sent && !sent.title) return saver.show('A customer needs a name.');
    saver.run(sent, fresh => {
      Object.assign(base, sent);
      adopt(fresh);
      refresh();
    }, discard);
  };
  const actions = efActions(form.querySelector('.ef-actions'), {isDirty: hasChanges, onSave: saveDetails, onDiscard: discard});
  efMount(form, {onChange: () => actions.sync(), onEscape: box => {
    if (box !== stateBox) return discard();
    box.value = base.customer_state;
    box.blur();
    settle();
  }});
  kindBox.addEventListener('change', () => actions.sync());
  stateButton.onclick = () => {
    const value = stateBox.value = customerNormalizeState(stateBox.value);
    if (value === base.customer_state) return saver.show('The state is unchanged.');
    // The reply carries the label's canonical spelling.
    saver.run({customer_state: value}, fresh => {
      base.customer_state = value;
      adopt(fresh);
      states.load();
      refresh();
    }, () => {
      stateBox.value = base.customer_state;
      settle();
    });
  };
  archive.onclick = () => {
    saver.run({archived: !ctx.task.archived}, fresh => {
      adopt(fresh);
      parts.links?.refresh();
    });
  };
  // A newer snapshot refreshes every clean control and keeps each unsaved one as typed.
  function adopt(fresh) {
    const keep = new Set(Object.keys(plain).filter(touched));
    const typed = new Set(profileKeys.filter(key => {
      const {value} = profileBox(key), saved = base.customer_profile[key];
      return value.trim() !== saved && !(key === 'notes' && value === saved);
    }));
    base = savedForm(Object.fromEntries(Object.entries(base).map(([key, value]) => [key, key in fresh ? fresh[key] : value])));
    for (const [key, [box]] of Object.entries(plain)) if (!keep.has(key)) box.value = base[key];
    for (const key of profileKeys) if (!typed.has(key)) profileBox(key).value = base.customer_profile[key];
    if (base.customer_state) states.extend(base.customer_state);
    paintArchive();
    settle();
    actions.sync();
  }
  latest.onclick = () => saver.adoptLatest(adopt);
  const [tasks, emails, context, activity] = ['Linked tasks', 'Email conversations', 'Context', 'Recent activity'].map(recordSection);
  const type = ctx.typeEditor ? recordTypeSection(ctx) : null;
  el.replaceChildren(form, ...(type ? [type.section] : []), tasks.section, emails.section, context.section, activity.section);
  if (type) parts.type = type;
  states.load();
  Object.assign(parts, {
    links: recordTaskLinks(tasks, ctx),
    emails: recordRelated(emails.body, ctx, 'email'),
    context: recordRelated(context.body, ctx, 'context'),
    activity: recordActivity(activity.body, ctx),
  });
  return {
    dirty: () => hasChanges() || touched('customer_state') || !!type?.dirty(),
    adopt(fresh) {
      adopt(fresh);
      type?.adopt(fresh);
    },
    onShow() {
      for (const name of ['links', 'emails', 'context', 'activity']) parts[name].refresh();
      states.load();
    },
    dispose() {
      states.dispose();
      for (const part of Object.values(parts)) part.dispose();
    },
  };
}
// The stored link of an Email record is a historical reference; the conversation is never fetched.
function recordEmailMount(el) {
  el.innerHTML = '<div class="record-email-body"></div>';
  historicalEmailMount(el.querySelector('.record-email-body'));
  return {dirty: () => false, onShow() {}, dispose() {}};
}
const RECORD_RENDERERS = {story: recordStoryMount, customer: recordCustomerMount, email: recordEmailMount};
