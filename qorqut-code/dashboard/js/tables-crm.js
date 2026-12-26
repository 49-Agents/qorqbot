function crmTableMount(host, {project, table, onTable, onOpenRecord, draftKey, drafts, isActive, onUnavailable, onAvailable}) {
  let current = table, entries = [], cursor = null, loading = false, generation = 0, alive = true, saving = false, unavailable = false, retrying = false, timer;
  let error, tbody, empty, metaEpoch = 0, stageUndo = null, editingCell = null;
  const view = {query: '', order: '', descending: false, archived: false, removed: false};
  const $ = selector => host.querySelector(selector);
  const each = (selector, action) => host.querySelectorAll(selector).forEach(action);
  const draft = () => drafts.get(draftKey);
  const dirty = () => !!draft()?.edits.size;
  const busy = () => saving || dirty() || !!editingCell;
  const open = () => alive && !unavailable;
  // false once the mount, its selection or its access is gone: late replies are dropped
  const live = () => open() && isActive();
  const filter = () => ({include_archived: view.archived, include_removed: view.removed, ...(view.query ? {query: view.query} : {}),
    ...(view.order ? {order_by: view.order, descending: view.descending} : {})});
  const readonly = () => !!current.archived;
  const stages = () => current.crm_config?.stages || [];
  const fail = (failure, text) => { error.textContent = text ?? uiFailure(failure); error.hidden = false; };
  const lost = failure => accessLost(failure) || sourceGone(failure);
  const announce = text => { $('[data-crm-status]').textContent = text; };
  const available = () => (current.columns || []).filter(column => !['next_step', 'next-step', 'nextStep'].includes(String(column.id || ''))
    && String(column.name || '').trim().toLowerCase() !== 'next step' && column.record_field !== 'title');
  const columnKey = `crm:leading-columns:${project || 'global'}:${table.id}`;
  let leading = null;   // up to two column ids shown first; kept in localStorage
  try { const saved = JSON.parse(localStorage.getItem(columnKey)); if (Array.isArray(saved)) leading = saved.filter(id => typeof id === 'string').slice(0, 2); } catch (_) {}
  const leadingIds = () => leading ?? available().slice(0, 2).map(column => column.id);
  const columns = () => {
    const all = available(), first = leadingIds();
    return [...first.map(id => all.find(column => column.id === id)).filter(Boolean), ...all.filter(column => !first.includes(column.id))];
  };
  const openRecord = entry => {
    const report = failure => { if (open()) fail(failure); };
    try {
      const result = typeof onOpenRecord === 'function' ? onOpenRecord(entry) : crmOpenRecord(entry, {onClosed: () => refresh()});
      return typeof result?.then === 'function' ? result.catch(report) : result;
    } catch (failure) { report(failure); }
  };
  const cellFor = (row, id) => [...row?.querySelectorAll('[data-column]') || []].find(node => node.dataset.column === id);
  const rowFor = id => [...host.querySelectorAll('tr[data-entry-id]')].find(row => row.dataset.entryId === id);
  const restoreStageFocus = id => rowFor(id)?.querySelector('.crm-stage-cycle')?.focus();
  const setStage = (entryId, revision, stage) => crmCall(project, 'crm_entries_update',
    {table_id: current.id, entry_id: entryId, expected_revision: revision, changes: {stage_id: stage}, idempotency_key: newRequestId()});
  const getTable = async () => (await crmCall(project, 'tables_get', {table_id: current.id})).table;

  function chooseStage(button, entry) {
    if (readonly() || busy() || entry.removed || entry.unavailable) return;
    const {revision} = current;
    const choices = [{value: '', label: 'No stage'}, ...stages().map(stage => ({value: stage.id, label: stage.name, disabled: !!stage.archived}))];
    dropdown(button, choices, value => {
      if (!live() || busy() || current.revision !== revision || entry.removed || (entry.stage_id || '') === value) return;
      const next = value ? stages().find(stage => !stage.archived && stage.id === value) : {id: null, name: 'No stage'};
      if (next) void changeStage(entry, next);
    }, entry.stage_id || '');
  }
  function clearUndo(message = '') {
    if (!stageUndo) return;
    stageUndo = null;
    const undo = $('[data-crm-undo]');
    if (undo) { undo.hidden = undo.disabled = true; undo.onclick = null; }
    if (message && open()) announce(message);
  }
  async function writingStage(action, conflictText, focus) {
    saving = true; error.hidden = true; syncDraft(); paint();
    try { await action(); }
    catch (failure) {
      if (!alive) return;
      if (lost(failure)) return invalidate();
      const message = crmConflict(failure) ? conflictText : uiFailure(failure);
      fail(failure, message);
      if (crmConflict(failure)) {
        await reloadTable();
        if (open()) { await load(); fail(failure, message); }
      }
    } finally {
      saving = false;
      if (open()) { paint(); focus?.(); }
    }
  }
  function adoptResult(result) {
    adopt(result.table);
    if (draft()) draft().baseRevision = result.table.revision;
  }
  async function changeStage(entry, next) {
    const previous = entry.stage_id ?? null;
    const focused = host.contains(document.activeElement) && document.activeElement.classList.contains('crm-stage-cycle');
    await writingStage(async () => {
      const result = await setStage(entry.id, current.revision, next.id);
      if (!live()) return;
      adoptResult(result);
      const changed = entries.find(item => item.id === entry.id);
      if (changed) changed.stage_id = next.id;
      stageUndo = {entryId: entry.id, previous, current: next.id, revision: result.table.revision};
      announce(`${entry.record?.title || 'Record'} moved to ${next.name}.`);
      const undo = $('[data-crm-undo]');
      undo.hidden = false;
      undo.disabled = dirty();
      undo.onclick = () => undoStage(stageUndo);
      paint();
    }, 'The table changed. The stage was not saved; the latest records have been reloaded.', focused ? () => restoreStageFocus(entry.id) : null);
  }
  async function undoStage(token) {
    if (!token || token !== stageUndo || saving || dirty() || readonly()) return;
    const entry = entries.find(item => item.id === token.entryId);
    if (!entry || entry.unavailable || entry.removed || entry.stage_id !== token.current || current.revision !== token.revision)
      return clearUndo('Undo is no longer available because this record changed.');
    const focused = host.contains(document.activeElement) && document.activeElement.hasAttribute('data-crm-undo');
    await writingStage(async () => {
      const fresh = await getTable();
      if (!live()) return;
      if (fresh.revision !== token.revision) {
        adopt(fresh);
        await load();
        if (open()) announce('The table changed elsewhere. Undo is no longer available.');
        return clearUndo();
      }
      if (entry.stage_id !== token.current) return clearUndo('The stage changed elsewhere. Undo is no longer available.');
      const result = await setStage(token.entryId, token.revision, token.previous);
      if (!live()) return;
      adoptResult(result);
      entry.stage_id = token.previous;
      stageUndo = null;
      announce('Stage change undone.');
      await load();
    }, 'The table changed. The stage was not undone; the latest records have been reloaded.', focused ? () => restoreStageFocus(token.entryId) : null);
  }

  function edit(entry, column, value, same) {
    if (!draft()) drafts.set(draftKey, {crm: true, table: current, baseRevision: current.revision, edits: new Map(), attempts: new Map()});
    const {edits} = draft(), record = edits.get(entry.id) || {cells: new Map()};
    if (same) record.cells.delete(column.id); else record.cells.set(column.id, value);
    if (record.cells.size) edits.set(entry.id, record); else edits.delete(entry.id);
    if (!edits.size) drafts.delete(draftKey);
    syncDraft();
  }
  function syncDraft() {
    if (unavailable) return;
    const pending = dirty(), frozen = busy(), locked = frozen || readonly();
    $('[data-crm-draft]').hidden = !pending && !editingCell;
    const undo = $('[data-crm-undo]');
    undo.hidden = !stageUndo;
    undo.disabled = pending || saving || !stageUndo;
    each('[data-crm-sort],[data-crm-query],[data-crm-archived],[data-crm-removed],[data-crm-more],[data-crm-leading]', node => { node.disabled = frozen; });
    each('[data-crm-remove],[data-crm-restore]', node => { node.disabled = locked; node.title = pending ? 'Save or discard your edits first' : ''; });
    each('.crm-stage-cycle', node => { node.disabled = locked; });
    // Inputs freeze during a write, so its success cannot discard a newer edit.
    if (saving) each('tbody input,tbody select,tbody textarea', node => { node.disabled = true; });
    const save = $('[data-crm-save]');
    save.disabled = $('[data-crm-discard]').disabled = saving;
    save.textContent = saving ? 'Saving...' : 'Save';
  }
  function paintHead() {
    const numeric = column => column.type === 'number' ? 'crm-numeric' : '';
    host.querySelector('thead').innerHTML = `<tr><th scope="col">Record</th>${stages().length ? '<th scope="col" class="crm-stage">Stage</th>' : ''}${columns().map(column => {
      const sortable = !column.record_field && ['text', 'number', 'boolean', 'date'].includes(column.type), name = esc(column.name);
      return `<th scope="col" class="${numeric(column)}"${view.order === column.id ? ` aria-sort="${view.descending ? 'descending' : 'ascending'}"` : ''}>`
        + `${sortable ? `<button type="button" class="crm-sort" data-crm-sort="${esc(column.id)}" aria-label="Sort by ${name}">${name}</button>` : name}</th>`;
    }).join('')}<th scope="col" class="crm-actions"><span class="crm-sr">Actions</span></th></tr>`;
  }
  function localCell(entry, column) {
    const td = elt('td', column.type === 'number' ? 'crm-numeric' : '');
    td.dataset.column = column.id;
    const record = draft()?.edits.get(entry.id), changed = !!record?.cells.has(column.id);
    const source = entry.local_cells && Object.hasOwn(entry.local_cells, column.id) ? entry.local_cells : entry.cells;
    const original = source && Object.hasOwn(source, column.id) ? source[column.id] : null;
    const value = changed ? record.cells.get(column.id) : original;
    const label = `${column.name} for ${entry.record?.title || 'entry'}`, locked = readonly() || saving || !!entry.removed;
    const mark = () => td.classList.toggle('data-modified', draft()?.edits.get(entry.id)?.cells.has(column.id) || false);
    td.classList.toggle('data-modified', changed);
    const cellKey = JSON.stringify([entry.id, column.id]);
    if (editingCell !== cellKey) {
      const shown = column.type === 'boolean' ? (value == null ? '—' : value ? 'Yes' : 'No') : crmValue(value) || '—';
      const button = crmButton(`Edit ${label}`, 'data-cell crm-edit-cell', shown);
      button.disabled = locked;
      button.onclick = () => {
        editingCell = cellKey;
        paint();
        cellFor(rowFor(entry.id), column.id)?.querySelector('input,textarea')?.focus();
      };
      td.append(button);
      return td;
    }
    if (column.type === 'boolean') {
      const box = elt('input');
      box.type = 'checkbox';
      box.setAttribute('aria-label', label);
      Object.assign(box, {checked: value === true, indeterminate: value == null, disabled: locked});
      box.onchange = () => { edit(entry, column, box.checked, box.checked === original); mark(); };
      td.append(box);
      return td;
    }
    const input = elt(column.type === 'text' || column.type === 'json' ? 'textarea' : 'input', 'data-cell-input');
    if (input.tagName === 'INPUT') { input.type = column.type; if (column.type === 'number') input.step = 'any'; }
    else input.rows = 1;
    const grow = () => {
      if (input.tagName !== 'TEXTAREA') return;
      input.style.height = 'auto';
      input.style.height = `${Math.min(input.scrollHeight, 320)}px`;
    };
    input.setAttribute('aria-label', label);
    input.dataset.cellInput = column.id;
    const shown = column.type === 'json' && original != null ? JSON.stringify(original) : dataValue(original);
    input.value = changed ? value : shown;
    input.disabled = locked;
    input.oninput = () => {
      grow();
      input.setCustomValidity('');
      try { dataParseCell(input.value, column, input); } catch (failure) { input.setCustomValidity(failure.message); }
      edit(entry, column, input.value, input.value === shown && !input.validity.badInput);
      mark();
    };
    td.append(input);
    queueMicrotask(grow);   // measured once it is in the table
    return td;
  }
  function row(entry) {
    const tr = elt('tr'), actions = elt('td', 'crm-actions');
    tr.dataset.entryId = entry.id;
    // An unavailable record shows only its membership: no cached title, cells, stage or scope.
    if (entry.unavailable) {
      tr.classList.add('crm-unavailable');
      const td = elt('td', 'crm-unavailable-cell', 'This record is unavailable.');
      td.colSpan = columns().length + 1 + (stages().length ? 1 : 0);
      if (!entry.removed) actions.append(removeButton(entry, 'this unavailable entry'));
      tr.append(td, actions);
      return tr;
    }
    const record = entry.record || {}, title = record.title || 'entry';
    const openButton = crmButton(`Open record ${record.title || ''}`, 'data-cell crm-open', record.title || 'Untitled');
    openButton.onclick = () => openRecord(entry);
    const marker = elt('span', 'crm-record-marker'), identity = elt('div', 'crm-record-identity'), name = elt('td', 'crm-record-cell');
    marker.innerHTML = taskShowsState(record) ? tDotHtml(record.status || 'open') : taskTypeIcon(record.task_type);
    identity.append(marker, openButton);
    name.append(identity);
    tr.append(name);
    tr.classList.toggle('crm-removed', !!entry.removed);
    if (stages().length) {
      const td = elt('td', 'crm-stage'), label = stages().find(stage => stage.id === entry.stage_id)?.name || entry.stage_id || 'No stage';
      const button = crmButton(`Stage for ${title}: ${label}`, 'data-cell crm-stage-cycle', label);
      button.disabled = readonly() || busy() || !!entry.removed;
      button.setAttribute('aria-haspopup', 'listbox');
      button.onclick = () => chooseStage(button, entry);
      td.append(button);
      tr.append(td);
    }
    for (const column of columns()) {
      if (!column.record_field) { tr.append(localCell(entry, column)); continue; }
      const td = elt('td', `crm-shared${column.type === 'number' ? ' crm-numeric' : ''}`), value = crmValue(entry.cells?.[column.id]);
      td.dataset.column = column.id;
      const button = crmButton(`${column.name}: ${value}. Open record to edit`, 'data-cell', value.slice(0, 300) || '-');
      button.title = 'Shared field. Opens the record to edit.';
      button.onclick = () => openRecord(entry);
      td.append(button);
      tr.append(td);
    }
    if (entry.removed) {
      const restore = crmButton(`Restore ${title} to CRM`, '', 'Restore');
      restore.dataset.crmRestore = '';
      restore.onclick = () => structural(() => crmCall(project, 'crm_entries_add',
        {table_id: current.id, expected_revision: current.revision, record: crmRecordRef(entry), idempotency_key: newRequestId()}));
      actions.append(restore);
    } else actions.append(removeButton(entry, title));
    tr.append(actions);
    tr.addEventListener('click', event => {
      const cell = event.target.closest('td');
      if (!cell || cell.matches('.crm-actions, .crm-stage') || event.target.closest('button,input,select,textarea,a,[contenteditable="true"]')) return;
      openRecord(entry);
    });
    return tr;
  }
  function removeButton(entry, label) {
    const button = crmButton(`Remove ${label} from CRM`, '', '');
    button.innerHTML = SVG_X;
    button.dataset.crmRemove = '';
    button.title = 'Removes the membership only. The record and its history are unchanged.';
    button.onclick = async () => {
      if (await crmConfirmRemove()) await structural(() => crmCall(project, 'crm_entries_remove',
        {table_id: current.id, entry_id: entry.id, expected_revision: current.revision, idempotency_key: newRequestId()}));
    };
    return button;
  }
  async function structural(operation) {
    error.hidden = true;
    try {
      const result = await operation();
      if (result?.table) adopt(result.table);
      await load();
    } catch (failure) {
      if (!alive) return;
      if (lost(failure)) return invalidate();
      fail(failure);
      if (crmConflict(failure)) await reloadTable();
    }
  }
  function adopt(next) {
    if (!live() || next?.id !== current.id) return;
    if (stageUndo && next.revision !== stageUndo.revision) clearUndo('The table changed elsewhere. Undo is no longer available.');
    current = next;
    const title = $('.crm-title');
    if (title) title.textContent = next.title || '';
    onTable?.(next);
    const pending = draft();
    if (pending) pending.table = next;
  }
  async function reloadTable() {
    const epoch = ++metaEpoch;
    try {
      const fresh = await getTable();
      if (epoch !== metaEpoch || !live()) return;
      clearUndo('The table was refreshed. Undo is no longer available.');
      adopt(fresh);
      paintHead();
    } catch (failure) { if (epoch === metaEpoch && alive && lost(failure)) invalidate(); }
  }
  function invalidate() {
    if (!open()) return;
    unavailable = true; generation++; metaEpoch++; loading = saving = false; entries = []; cursor = null;
    clearTimeout(timer);
    clearUndo();
    drafts.delete(draftKey);
    current = {id: current.id, columns: [], crm_config: null, archived: true, unavailable: true};
    const box = elt('div', 'crm-unavailable-state'), text = elt('p', 'muted', 'This table is unavailable.');
    text.setAttribute('role', 'status');
    const again = crmButton('Check access again', 'btn-line btn-sm', 'Check again');
    again.onclick = () => retry(again, text);
    box.append(text, again);
    host.replaceChildren(box);
    try { onUnavailable?.(); } catch (_) {}
  }
  const entryList = (tableId, extra) => crmCall(project, 'crm_entries_list', {table_id: tableId, limit: CRM_PAGE, ...extra});
  // Restored only after both the Table and its rows were read afresh.
  async function retry(button, text) {
    if (retrying) return;
    retrying = button.disabled = true;
    text.textContent = 'Checking access…';
    const epoch = ++metaEpoch, mine = generation;
    const stale = () => !alive || epoch !== metaEpoch || mine !== generation || !isActive();
    try {
      const fresh = await getTable();
      if (stale()) return;
      const first = await entryList(fresh.id, {include_archived: false, include_removed: false});
      if (stale()) return;
      unavailable = false; current = fresh;
      Object.assign(view, {query: '', order: '', descending: false, archived: false, removed: false});
      build();
      entries = first.items || []; cursor = first.next_cursor || null;
      paint();
      try { onAvailable?.(fresh); } catch (_) {}
    } catch (failure) {
      if (!alive || !unavailable) return;
      text.textContent = lost(failure) ? 'This table is unavailable.' : uiFailure(failure, {load: true});
      button.disabled = false;
    } finally { retrying = false; }
  }
  function paint() {
    if (unavailable) return;
    paintHead();
    tbody.replaceChildren(...entries.map(row));
    empty.hidden = entries.length > 0 || loading;
    empty.textContent = view.query || view.archived || view.removed ? 'No matching records.' : 'No records in this table.';
    const count = $('[data-crm-count]'), total = current.row_count;
    count.hidden = !Number.isFinite(total);
    if (!count.hidden) count.textContent = `${total} ${total === 1 ? 'record' : 'records'}`;
    $('[data-crm-more]').hidden = !cursor;
    syncDraft();
  }
  // keep > 0: read pages until that many entries are covered again.
  async function load(append = false, keep = 0) {
    if (unavailable || (loading && append)) return;
    const own = ++generation;
    loading = true;
    const stale = () => !alive || own !== generation || unavailable || !isActive();
    try {
      let after = append ? cursor : null, data;
      const items = [];
      do {
        data = await entryList(current.id, {...filter(), ...(after ? {cursor: after} : {})});
        if (stale()) return;
        items.push(...(data.items || []));
        after = data.next_cursor || null;
      } while (keep && after && items.length < keep);
      if (data.table_revision !== current.revision && !dirty()) { await reloadTable(); if (stale()) return; }
      if (stageUndo) {
        const moved = items.find(item => item.id === stageUndo.entryId);
        if (moved && (moved.unavailable || moved.removed || moved.stage_id !== stageUndo.current)) clearUndo('The stage changed elsewhere. Undo is no longer available.');
      }
      const seen = new Set(append ? entries.map(entry => entry.id) : []), next = items.filter(entry => !seen.has(entry.id));
      entries = append ? [...entries, ...next] : next;
      cursor = after;
      error.hidden = true;
    } catch (failure) {
      if (!alive || own !== generation) return;
      if (lost(failure)) { loading = false; return invalidate(); }
      fail(failure, crmConflict(failure) ? 'Table changed while loading. Refresh to read the current version.' : uiFailure(failure, {load: true}));
    } finally { if (own === generation) loading = false; }
    if (alive && own === generation) paint();
  }
  const refresh = () => { clearUndo('The table was refreshed. Undo is no longer available.'); return load(false, entries.length); };
  const sortClick = event => {
    const sort = event.target.closest('[data-crm-sort]');
    if (!sort || saving || dirty()) return;
    const order = sort.dataset.crmSort, focused = document.activeElement === sort;
    view.descending = view.order === order && !view.descending;
    view.order = order;
    cursor = null;
    void load().then(() => {
      if (focused && open()) [...host.querySelectorAll('[data-crm-sort]')].find(button => button.dataset.crmSort === order)?.focus();
    });
  };
  host.addEventListener('click', sortClick);
  async function save() {
    const pending = draft();
    if (saving) return;
    if (!pending) { editingCell = null; paint(); return; }
    for (const input of host.querySelectorAll('.data-cell-input')) if (!input.reportValidity()) return;
    saving = true; error.hidden = true; syncDraft();
    let revision = pending.baseRevision, failed = false;
    try {
      for (const [entryId, record] of [...pending.edits]) {
        const changes = {cells: Object.fromEntries([...record.cells].map(([id, value]) => [id, dataParseCell(value, current.columns.find(column => column.id === id))]))};
        const args = {table_id: current.id, entry_id: entryId, expected_revision: revision, changes};
        const binding = JSON.stringify(args), previous = pending.attempts.get(entryId);
        const attempt = previous?.binding === binding ? previous : {binding, key: newRequestId()};
        pending.attempts.set(entryId, attempt);
        const result = await crmCall(project, 'crm_entries_update', {...args, idempotency_key: attempt.key});
        revision = pending.baseRevision = result.table.revision;
        pending.edits.delete(entryId);
        pending.attempts.delete(entryId);
        const shown = entries.find(entry => entry.id === entryId);
        if (shown) shown.local_cells = {...(shown.local_cells || shown.cells), ...changes.cells};   // kept if a later write fails
        adopt(result.table);
      }
      drafts.delete(draftKey);
      editingCell = null;
    } catch (failure) {
      failed = true;
      if (lost(failure)) { saving = false; return invalidate(); }
      if (!crmConflict(failure)) fail(failure);
      else {
        fail(failure, 'Changed since you opened it. Your edits are kept. Reload the latest table to continue.');
        const reload = crmButton('Reload latest table', 'btn-line btn-sm', 'Reload latest');
        reload.onclick = async () => {
          await reloadTable();
          if (draft()) draft().baseRevision = current.revision;
          error.hidden = true;
          await load();
        };
        error.append(' ', reload);
      }
    } finally { saving = false; }
    if (alive) { if (failed) paint(); else await load(); }
  }
  function discard() {
    editingCell = null;
    drafts.delete(draftKey);
    if (open()) void load();
  }
  function build() {
    host.replaceChildren();
    host.classList.add('crm-table');
    const option = (flag, label) => `<label><input type="checkbox" ${flag}>${label}</label>`;
    const leadingOptions = () => available().map(column =>
      option(`data-crm-leading="${esc(column.id)}" ${leadingIds().includes(column.id) ? 'checked' : ''}`, esc(column.name))).join('');
    host.innerHTML = `<header class="crm-header"><div class="crm-heading"><h2 class="crm-title">${esc(current.title || '')}</h2><span class="crm-record-count" data-crm-count></span></div>
      ${current.description ? `<details class="crm-description"><summary>About this CRM</summary><p>${esc(current.description)}</p></details>` : ''}
      <div class="crm-tools">${searchField({placeholder: "Search records", className: "crm-search-label", attrs: {"data-crm-query": true}})}
      <button type="button" class="btn-line btn-sm" data-crm-export>Export CSV</button>
      <details class="crm-options"><summary aria-label="CRM view options" title="View options">⋯</summary><div class="crm-options-body">
        ${option('data-crm-archived', 'Show archived records')}
        ${option('data-crm-removed', 'Show removed entries')}
        <fieldset><legend>Leading fields</legend><p>Choose up to two to show first.</p>${leadingOptions()}</fieldset>
      </div></details></div></header>
    <p class="data-error" data-crm-error role="alert" hidden></p>
    <div class="data-grid-wrap crm-grid-wrap"><table class="data-grid crm-grid"><thead></thead><tbody></tbody></table></div>
    <p class="data-empty muted" data-crm-empty role="status" hidden></p>
    <footer class="data-footer"><span data-crm-status role="status" aria-live="polite"></span><button type="button" class="btn-sm crm-undo" data-crm-undo hidden>Undo</button><button type="button" class="btn-line btn-sm" data-crm-more hidden>Load more</button>
      <div class="crm-draft-actions" data-crm-draft hidden><button type="button" class="btn-sm" data-crm-discard>Discard</button><button type="button" class="btn-main btn-sm" data-crm-save>Save</button></div></footer>`;
    error = $('[data-crm-error]'); tbody = $('tbody'); empty = $('[data-crm-empty]');
    $('[data-crm-query]').oninput = event => {
      view.query = event.target.value.trim();
      clearTimeout(timer);
      timer = setTimeout(() => { if (alive) load(); }, 300);
    };
    for (const name of ['archived', 'removed']) $(`[data-crm-${name}]`).onchange = event => { view[name] = event.target.checked; load(); };
    $('[data-crm-more]').onclick = () => load(true);
    $('[data-crm-export]').onclick = event => { void dataExportCsv(project, current, event.currentTarget, filter()); };
    $('[data-crm-save]').onclick = save;
    $('[data-crm-discard]').onclick = discard;
    each('[data-crm-leading]', box => { box.onchange = () => {
      const picked = [...host.querySelectorAll('[data-crm-leading]:checked')];
      if (picked.length > 2) { box.checked = false; return; }
      leading = picked.map(input => input.dataset.crmLeading);
      try { localStorage.setItem(columnKey, JSON.stringify(leading)); } catch (_) {}
      paint();
    }; });
    paintHead();
  }
  build();
  void load();
  return {dirty, refresh, discard, save: async () => { await save(); return !dirty() && !unavailable; },
    dispose() { alive = false; generation++; clearTimeout(timer); host.removeEventListener('click', sortClick); host.replaceChildren(); }};
}
