// The CRM view of a Table on the existing Tables screen (project and Global). Rows are memberships in independent Task
// records: shared fields are read from the Task and open its editor, local cells keep their draft/save/conflict behaviour,
// and stage changes save independently. Remove deletes only the membership. Depends on js/crm.js and js/tables.js.
function crmTableMount(host, {project, table, onTable, onOpenRecord, draftKey, drafts, isActive, onUnavailable, onAvailable}) {
  let current = table, entries = [], cursor = null, loading = false, generation = 0, alive = true, saving = false, unavailable = false, timer;
  let error, tbody, empty, metaEpoch = 0, stageUndo = null, editingCell = null;
  const view = {query: '', order: '', descending: false, archived: false, removed: false};
  const draft = () => drafts.get(draftKey);
  const readonly = () => !!current.archived;
  const stages = () => current.crm_config?.stages || [];
  const activeStages = () => stages().filter(stage => !stage.archived);
  const availableColumns = () => (current.columns || []).filter(column => {
    const id = String(column.id || '');
    const name = String(column.name || '').trim().toLowerCase();
    if (['next_step', 'next-step', 'nextStep'].includes(id) || name === 'next step') return false;
    return column.record_field !== 'title';
  });
  const columnKey = `crm:leading-columns:${project || 'global'}:${table.id}`;
  let leadingColumns = null;
  try { const saved = JSON.parse(localStorage.getItem(columnKey) || 'null'); if (Array.isArray(saved)) leadingColumns = saved.filter(id => typeof id === 'string').slice(0, 2); } catch (_) {}
  const columns = () => {
    const all = availableColumns(), chosen = leadingColumns ?? all.slice(0, 2).map(column => column.id);
    return [...chosen.map(id => all.find(column => column.id === id)).filter(Boolean), ...all.filter(column => !chosen.includes(column.id))];
  };
  const $q = selector => host.querySelector(selector);
  const fail = (failure, text) => { error.textContent = text ?? uiFailure(failure); error.hidden = false; };
  const dirty = () => !!draft() && (draft().edits.size > 0);
  const originalLocal = (entry, column) => entry.local_cells && Object.hasOwn(entry.local_cells, column.id) ? entry.local_cells[column.id] : entry.cells && Object.hasOwn(entry.cells, column.id) ? entry.cells[column.id] : null;
  const openRecord = entry => {
    try {
      const result = typeof onOpenRecord === 'function' ? onOpenRecord(entry) : crmOpenRecord(entry, {onClosed: () => refresh()});
      return result && typeof result.then === 'function' ? result.catch(failure => { if (alive && !unavailable) fail(failure); }) : result;
    } catch (failure) { if (alive && !unavailable) fail(failure); return undefined; }
  };

  const stageLabel = entry => stages().find(stage => stage.id === entry.stage_id)?.name || entry.stage_id || 'No stage';
  const stageButton = entryId => [...host.querySelectorAll('tr[data-entry-id]')].find(row => row.dataset.entryId === entryId)?.querySelector('.crm-stage-cycle');
  function chooseStage(button, entry) {
    if (readonly() || saving || dirty() || editingCell || entry.removed || entry.unavailable) return;
    const revision = current.revision;
    const choices = [{value: '', label: 'No stage'}, ...stages().map(stage => ({value: stage.id, label: stage.name, disabled: !!stage.archived}))];
    dropdown(button, choices, value => {
      if (!live() || saving || dirty() || editingCell || current.revision !== revision || entry.removed) return;
      if ((entry.stage_id || '') === value) return;
      const next = value ? activeStages().find(stage => stage.id === value) : {id: null, name: 'No stage'};
      if (next) void changeStage(entry, next);
    }, entry.stage_id || '');
  }
  function clearStageUndo(message = '') {
    if (!stageUndo) return;
    stageUndo = null;
    const undo = $q('[data-crm-undo]');
    if (undo) { undo.hidden = true; undo.disabled = true; undo.onclick = null; }
    if (message && alive && !unavailable) $q('[data-crm-status]').textContent = message;
  }
  async function changeStage(entry, next) {
    const previous = entry.stage_id ?? null;
    const restoreFocus = host.contains(document.activeElement) && document.activeElement.classList.contains('crm-stage-cycle');
    entry._stageSaving = true; saving = true; error.hidden = true; syncDraft(); paint();
    try {
      const args = {table_id: current.id, entry_id: entry.id, expected_revision: current.revision, changes: {stage_id: next.id}};
      const result = await crmCall(project, 'crm_entries_update', {...args, idempotency_key: newRequestId()});
      if (!live()) return;
      adopt(result.table);
      if (draft()) draft().baseRevision = result.table.revision;
      const changed = entries.find(item => item.id === entry.id);
      if (changed) changed.stage_id = next.id;
      stageUndo = {entryId: entry.id, previous, current: next.id, revision: result.table.revision};
      const feedback = $q('[data-crm-status]');
      feedback.textContent = `${entry.record?.title || 'Record'} moved to ${next.name}.`;
      const undo = $q('[data-crm-undo]'); undo.hidden = false; undo.disabled = dirty();
      undo.onclick = () => writeStage(stageUndo);
      paint();
    } catch (failure) {
      if (!alive) return;
      if (accessLost(failure) || sourceGone(failure)) return invalidate();
      const message = crmConflict(failure) ? 'The table changed. The stage was not saved; the latest records have been reloaded.' : uiFailure(failure);
      fail(failure, message);
      if (crmConflict(failure)) { await reloadTable(); if (alive && !unavailable) { await load(); fail(failure, message); } }
    } finally {
      entry._stageSaving = false; saving = false;
      if (alive && !unavailable) { paint(); if (restoreFocus) stageButton(entry.id)?.focus(); }
    }
  }
  async function writeStage(token) {
    if (!token || token !== stageUndo || saving || dirty() || readonly()) return;
    const entry = entries.find(item => item.id === token.entryId);
    if (!entry || entry.unavailable || entry.removed || entry.stage_id !== token.current || current.revision !== token.revision) {
      clearStageUndo('Undo is no longer available because this record changed.'); return;
    }
    const restoreFocus = host.contains(document.activeElement) && document.activeElement.hasAttribute('data-crm-undo');
    entry._stageSaving = true; saving = true; error.hidden = true; syncDraft(); paint();
    try {
      // Confirm the Table revision before using this Undo token. An agent may have changed the same stage since it was shown.
      const fresh = (await crmCall(project, 'tables_get', {table_id: current.id})).table;
      if (!live()) return;
      if (fresh.revision !== token.revision) {
        adopt(fresh); await load();
        if (alive && !unavailable) $q('[data-crm-status]').textContent = 'The table changed elsewhere. Undo is no longer available.';
        clearStageUndo(); return;
      }
      if (entry.stage_id !== token.current) { clearStageUndo('The stage changed elsewhere. Undo is no longer available.'); return; }
      const args = {table_id: current.id, entry_id: token.entryId, expected_revision: token.revision, changes: {stage_id: token.previous}};
      const result = await crmCall(project, 'crm_entries_update', {...args, idempotency_key: newRequestId()});
      if (!live()) return;
      adopt(result.table); if (draft()) draft().baseRevision = result.table.revision; entry.stage_id = token.previous;
      stageUndo = null;
      $q('[data-crm-status]').textContent = 'Stage change undone.';
      await load();
    } catch (failure) {
      if (!alive) return;
      if (accessLost(failure) || sourceGone(failure)) return invalidate();
      const message = crmConflict(failure) ? 'The table changed. The stage was not undone; the latest records have been reloaded.' : uiFailure(failure);
      fail(failure, message);
      if (crmConflict(failure)) { await reloadTable(); if (alive && !unavailable) { await load(); fail(failure, message); } }
    } finally {
      entry._stageSaving = false; saving = false;
      if (alive && !unavailable) { paint(); if (restoreFocus) stageButton(token.entryId)?.focus(); }
    }
  }
  const edit = (entry, patch) => {
    if (!draft()) drafts.set(draftKey, {crm: true, table: current, baseRevision: current.revision, edits: new Map(), attempts: new Map()});
    const record = draft().edits.get(entry.id) || {cells: new Map()};
    if (patch.stage !== undefined) { if (patch.stage === (entry.stage_id ?? '')) delete record.stage; else record.stage = patch.stage; }
    if (patch.cell) {
      const [column, value, same] = patch.cell;
      if (same) record.cells.delete(column.id); else record.cells.set(column.id, value);
    }
    if (!record.cells.size && record.stage === undefined) draft().edits.delete(entry.id); else draft().edits.set(entry.id, record);
    if (!draft().edits.size) drafts.delete(draftKey);
    syncDraft();
  };
  function syncDraft() {
    if (unavailable) return;
    const pending = dirty();
    $q('[data-crm-draft]').hidden = !pending && !editingCell;
    const undo = $q('[data-crm-undo]'); undo.hidden = !stageUndo; undo.disabled = pending || saving || !stageUndo;
    host.querySelectorAll('[data-crm-sort]').forEach(node => { node.disabled = pending || saving || !!editingCell; });
    host.querySelectorAll('[data-crm-remove],[data-crm-restore]').forEach(node => { node.disabled = pending || saving || !!editingCell || readonly(); node.title = pending ? 'Save or discard your edits first' : ''; });
    host.querySelectorAll('[data-crm-query],[data-crm-archived],[data-crm-removed],[data-crm-more],[data-crm-leading]').forEach(node => { node.disabled = pending || saving || !!editingCell; });
    host.querySelectorAll('.crm-stage-cycle').forEach(node => { node.disabled = pending || saving || !!editingCell || readonly(); });
    // The submitted inputs are frozen while a write is pending, so a completing save can never discard a newer edit.
    if (saving) host.querySelectorAll('tbody input,tbody select,tbody textarea').forEach(node => { node.disabled = true; });
    $q('[data-crm-save]').disabled = saving; $q('[data-crm-discard]').disabled = saving;
    $q('[data-crm-save]').textContent = saving ? 'Saving...' : 'Save';
  }
  function paintHead() {
    const head = host.querySelector('thead');
    const sortable = column => !column.record_field && ['text', 'number', 'boolean', 'date'].includes(column.type);
    head.innerHTML = `<tr><th scope="col">Record</th>${stages().length ? '<th scope="col" class="crm-stage">Stage</th>' : ''}${columns().map(column => {
      const active = view.order === column.id, sort = sortable(column);
      return `<th scope="col" class="${column.type === 'number' ? 'crm-numeric' : ''}"${active ? ` aria-sort="${view.descending ? 'descending' : 'ascending'}"` : ''}>${sort ? `<button type="button" class="crm-sort" data-crm-sort="${esc(column.id)}" aria-label="Sort by ${esc(column.name)}">${esc(column.name)}</button>` : esc(column.name)}</th>`;
    }).join('')}<th scope="col" class="crm-actions"><span class="crm-sr">Actions</span></th></tr>`;
    $q('[data-crm-stage-filter]')?.remove();
  }
  function localCell(entry, column) {
    const td = crmNode('td', column.type === 'number' ? 'crm-numeric' : ''); td.dataset.column = column.id;
    const record = draft()?.edits.get(entry.id);
    const changed = record?.cells.has(column.id);
    const original = originalLocal(entry, column);
    const label = `${column.name} for ${entry.record?.title || 'entry'}`;
    td.classList.toggle('data-modified', !!changed);
    const cellKey = JSON.stringify([entry.id, column.id]);
    if (editingCell !== cellKey) {
      const value = changed ? record.cells.get(column.id) : original;
      const shown = column.type === 'boolean' ? (value == null ? '—' : value ? 'Yes' : 'No') : crmValue(value) || '—';
      const button = crmButton(`Edit ${label}`, 'data-cell crm-edit-cell', shown);
      button.disabled = readonly() || saving || !!entry.removed;
      button.onclick = () => {
        editingCell = cellKey; paint();
        const cell = [...tbody.querySelectorAll('tr')].find(row => row.dataset.entryId === entry.id);
        const target = [...(cell?.querySelectorAll('[data-column]') || [])].find(node => node.dataset.column === column.id);
        target?.querySelector('input,textarea')?.focus();
      };
      td.append(button); return td;
    }
    if (column.type === 'boolean') {
      const box = crmNode('input'); box.type = 'checkbox'; box.setAttribute('aria-label', label);
      const value = changed ? record.cells.get(column.id) : original;
      box.checked = value === true; box.indeterminate = value == null; box.disabled = readonly() || saving || !!entry.removed;
      box.onchange = () => { edit(entry, {cell: [column, box.checked, box.checked === original]}); td.classList.toggle('data-modified', draft()?.edits.get(entry.id)?.cells.has(column.id) || false); };
      td.append(box); return td;
    }
    const input = crmNode(column.type === 'text' || column.type === 'json' ? 'textarea' : 'input', 'data-cell-input');
    if (input.tagName === 'INPUT') { input.type = column.type; if (column.type === 'number') input.step = 'any'; }
    input.setAttribute('aria-label', label); input.dataset.cellInput = column.id;
    const shown = column.type === 'json' && original != null ? JSON.stringify(original) : dataValue(original);
    input.value = changed ? record.cells.get(column.id) : shown;
    input.disabled = readonly() || saving || !!entry.removed;
    input.oninput = () => {
      input.setCustomValidity('');
      try { dataParseCell(input.value, column, input); } catch (failure) { input.setCustomValidity(failure.message); }
      edit(entry, {cell: [column, input.value, input.value === shown && !input.validity.badInput]});
      td.classList.toggle('data-modified', draft()?.edits.get(entry.id)?.cells.has(column.id) || false);
    };
    td.append(input); return td;
  }
  function row(entry) {
    const tr = crmNode('tr'); tr.dataset.entryId = entry.id;
    if (entry.unavailable) {
      // An unavailable record shows nothing but its membership position: no cached title, cells, stage or scope.
      tr.classList.add('crm-unavailable');
      const td = crmNode('td', 'crm-unavailable-cell', 'This record is unavailable.'); td.colSpan = columns().length + 1 + (stages().length ? 1 : 0);
      const actions = crmNode('td', 'crm-actions');
      actions.append(...(entry.removed ? [] : [removeButton(entry, 'this unavailable entry')]));
      tr.append(td, actions); return tr;
    }
    const record = entry.record || {};
    const ref = crmRecordRef(entry);
    const name = crmNode('td', 'crm-record-cell');
    const open = crmButton(`Open record ${record.title || ''}`, 'data-cell crm-open', record.title || 'Untitled');
    open.onclick = () => openRecord(entry);
    const marker = crmNode('span', 'crm-record-marker');
    marker.innerHTML = taskShowsState(record) ? tDotHtml(record.status || 'open') : taskTypeIcon(record.task_type);
    const identity = crmNode('div', 'crm-record-identity'); identity.append(marker, open); name.append(identity);
    tr.append(name);
    tr.classList.toggle('crm-removed', !!entry.removed);
    if (stages().length) {
      const td = crmNode('td', 'crm-stage');
      const button = crmButton(`Stage for ${record.title || 'entry'}: ${stageLabel(entry)}`, 'data-cell crm-stage-cycle', stageLabel(entry));
      button.disabled = readonly() || saving || dirty() || !!editingCell || !!entry.removed;
      button.setAttribute('aria-haspopup', 'listbox');
      button.onclick = () => chooseStage(button, entry); td.append(button); tr.append(td);
    }
    for (const column of columns()) {
      if (column.record_field) {
        const td = crmNode('td', `crm-shared${column.type === 'number' ? ' crm-numeric' : ''}`); td.dataset.column = column.id;
        const button = crmButton(`${column.name}: ${crmValue(entry.cells?.[column.id])}. Open record to edit`, 'data-cell', crmValue(entry.cells?.[column.id]).slice(0, 300) || '-');
        button.title = 'Shared field. Opens the record to edit.'; button.onclick = () => openRecord(entry);
        td.append(button); tr.append(td);
      } else tr.append(localCell(entry, column));
    }
    const actions = crmNode('td', 'crm-actions');
    if (entry.removed) {
      const restore = crmButton(`Restore ${record.title || 'entry'} to CRM`, 'quiet', 'Restore'); restore.dataset.crmRestore = '';
      restore.onclick = () => runStructural(() => crmCall(project, 'crm_entries_add', {table_id: current.id, expected_revision: current.revision, record: ref, idempotency_key: newRequestId()}));
      actions.append(restore);
    } else {
      actions.append(removeButton(entry, record.title || 'entry'));
    }
    tr.append(actions);
    tr.addEventListener('click', event => {
      const cell = event.target.closest('td');
      if (!cell || cell.classList.contains('crm-actions') || cell.classList.contains('crm-stage')) return;
      if (event.target.closest('button,input,select,textarea,a,[contenteditable="true"]')) return;
      openRecord(entry);
    });
    return tr;
  }
  function removeButton(entry, label) {
    const button = crmButton(`Remove ${label} from CRM`, 'quiet', ''); button.innerHTML = SVG_X; button.dataset.crmRemove = '';
    button.title = 'Removes the membership only. The record and its history are unchanged.';
    button.onclick = async () => {
      if (!await taskConfirm({title: 'Remove from this CRM?', message: 'This removes the entry from this table only. The record, its history and its other tables are unchanged.', confirmLabel: 'Remove from CRM'})) return;
      await runStructural(() => crmCall(project, 'crm_entries_remove', {table_id: current.id, entry_id: entry.id, expected_revision: current.revision, idempotency_key: newRequestId()}));
    };
    return button;
  }
  async function runStructural(operation) {
    error.hidden = true;
    try { const result = await operation(); if (result?.table) adopt(result.table); await load(); }
    catch (failure) {
      if (!alive) return;
      if (accessLost(failure) || sourceGone(failure)) return invalidate();
      fail(failure); if (crmConflict(failure)) await reloadTable();
    }
  }
  // Table metadata (title, columns, stages, entry count) is adopted everywhere it is shown; local drafts are left untouched.
  // A reply that outlives its mount, its selection or an unavailable state is dropped before it can touch local or outer state.
  const live = () => alive && !unavailable && isActive();
  function adopt(next) {
    if (!live() || next?.id !== current.id) return;
    if (stageUndo && next.revision !== stageUndo.revision) clearStageUndo('The table changed elsewhere. Undo is no longer available.');
    current = next; const title = $q('.crm-title'); if (title) title.textContent = next.title || '';
    onTable?.(next); const pending = draft(); if (pending) pending.table = next;
  }
  async function reloadTable() {
    const epoch = ++metaEpoch;
    try {
      const fresh = (await crmCall(project, 'tables_get', {table_id: current.id})).table;
      if (epoch !== metaEpoch || !live()) return;
      clearStageUndo('The table was refreshed. Undo is no longer available.');
      adopt(fresh); paintHead();
    } catch (failure) { if (epoch === metaEpoch && alive && (accessLost(failure) || sourceGone(failure))) invalidate(); /* otherwise the error text above stays */ }
  }
  // Revoked or removed access: drop every cached entry, cell, draft and editor, and leave only an honest unavailable state.
  function invalidate() {
    if (unavailable || !alive) return;
    unavailable = true; generation++; metaEpoch++; loading = false; saving = false; entries = []; cursor = null; clearTimeout(timer);
    clearStageUndo();
    drafts.delete(draftKey);
    // Nothing of the old Table (columns, stages, title) survives as the active reference.
    current = {id: current.id, columns: [], crm_config: null, archived: true, unavailable: true};
    host.replaceChildren();
    const box = crmNode('div', 'crm-unavailable-state');
    const text = crmNode('p', 'muted', 'This table is unavailable.'); text.setAttribute('role', 'status');
    const again = crmButton('Check access again', 'quiet', 'Check again');
    again.onclick = () => retry(again, text);
    box.append(text, again); host.append(box);
    try { onUnavailable?.(); } catch (_) { /* the host keeps its own state */ }
  }
  // The retry stays unavailable until fresh authorized Table metadata AND rows have both been read; only then are the
  // columns, configuration and outer controls restored, all from that fresh response.
  let retrying = false;
  async function retry(button, text) {
    if (retrying) return;
    retrying = true; button.disabled = true; text.textContent = 'Checking access…';
    const epoch = ++metaEpoch, mine = generation;
    try {
      const fresh = (await crmCall(project, 'tables_get', {table_id: current.id})).table;
      if (!alive || epoch !== metaEpoch || mine !== generation || !isActive()) return;
      const first = await crmCall(project, 'crm_entries_list', {table_id: fresh.id, limit: CRM_PAGE, include_archived: false, include_removed: false});
      if (!alive || epoch !== metaEpoch || mine !== generation || !isActive()) return;
      unavailable = false; current = fresh; entries = []; cursor = null; view.query = ''; view.order = ''; view.descending = false; view.archived = false; view.removed = false;
      build(); entries = first.items || []; cursor = first.next_cursor || null; paint();
      try { onAvailable?.(fresh); } catch (_) { /* the host keeps its own state */ }
    } catch (failure) {
      if (!alive || unavailable === false) return;
      text.textContent = accessLost(failure) || sourceGone(failure) ? 'This table is unavailable.' : uiFailure(failure, {load: true});
      button.disabled = false;
    } finally { retrying = false; }
  }
  function paint() {
    if (unavailable) return;
    paintHead(); tbody.replaceChildren(...entries.map(row));
    const text = view.query || view.archived || view.removed ? 'No matching records.' : 'No records in this table.';
    empty.hidden = entries.length > 0 || loading; empty.textContent = text;
    const count = $q('[data-crm-count]');
    count.hidden = !Number.isFinite(current.row_count);
    if (!count.hidden) count.textContent = `${current.row_count} records`;
    $q('[data-crm-more]').hidden = !cursor;
    syncDraft();
  }
  // keep > 0 re-reads pages until the entries already shown are covered again (a refresh keeps its pagination and filters).
  async function load(append = false, keep = 0) {
    if (unavailable || (loading && append)) return;
    const own = ++generation; loading = true;
    const stale = () => !alive || own !== generation || unavailable || !isActive();
    try {
      const args = after => ({table_id: current.id, limit: CRM_PAGE, include_archived: view.archived, include_removed: view.removed,
        ...(view.query ? {query: view.query} : {}), ...(view.order ? {order_by: view.order, descending: view.descending} : {}), ...(after ? {cursor: after} : {})});
      let after = append ? cursor : null, items = [], data;
      for (;;) {
        data = await crmCall(project, 'crm_entries_list', args(after));
        if (stale()) return;
        items.push(...(data.items || [])); after = data.next_cursor || null;
        if (!keep || !after || items.length >= keep) break;
      }
      if (data.table_revision !== current.revision && !dirty()) { await reloadTable(); if (stale()) return; }
      if (stageUndo) {
        const undoEntry = items.find(item => item.id === stageUndo.entryId);
        if (undoEntry && (undoEntry.unavailable || undoEntry.removed || undoEntry.stage_id !== stageUndo.current))
          clearStageUndo('The stage changed elsewhere. Undo is no longer available.');
      }
      const seen = new Set(append ? entries.map(entry => entry.id) : []);
      const next = items.filter(entry => !seen.has(entry.id));
      entries = append ? [...entries, ...next] : next; cursor = after; error.hidden = true;
    } catch (failure) {
      if (!alive || own !== generation) return;
      // Lost access (first page or later page) drops everything cached; any other failure keeps what is shown and the drafts.
      if (accessLost(failure) || sourceGone(failure)) { loading = false; return invalidate(); }
      fail(failure, crmConflict(failure) ? 'Table changed while loading. Refresh to read the current version.' : uiFailure(failure, {load: true}));
    } finally { if (own === generation) loading = false; }
    if (alive && own === generation) paint();
  }
  const refresh = () => { clearStageUndo('The table was refreshed. Undo is no longer available.'); return load(false, entries.length); };
  const sortClick = event => {
    const sort = event.target.closest('[data-crm-sort]'); if (!sort || saving || dirty()) return;
    const nextOrder = sort.dataset.crmSort, restoreFocus = document.activeElement === sort;
    view.descending = view.order === nextOrder ? !view.descending : false;
    view.order = nextOrder; cursor = null;
    void load().then(() => {
      if (!restoreFocus || !alive || unavailable) return;
      [...host.querySelectorAll('[data-crm-sort]')].find(button => button.dataset.crmSort === nextOrder)?.focus();
    });
  };
  host.addEventListener('click', sortClick);
  async function save() {
    const pending = draft(); if (saving) return; if (!pending) { editingCell = null; paint(); return; }
    for (const input of host.querySelectorAll('.data-cell-input')) if (!input.reportValidity()) return;
    saving = true; error.hidden = true; syncDraft();
    let revision = pending.baseRevision, failed = false;
    try {
      for (const [entryId, record] of [...pending.edits]) {
        const changes = {};
        if (record.cells.size) changes.cells = Object.fromEntries([...record.cells].map(([id, value]) => [id, dataParseCell(typeof value === 'boolean' ? value : value, current.columns.find(column => column.id === id))]));
        if (record.stage !== undefined) changes.stage_id = record.stage === '' ? null : record.stage;
        const args = {table_id: current.id, entry_id: entryId, expected_revision: revision, changes};
        const binding = JSON.stringify(args), previous = pending.attempts.get(entryId);
        const attempt = previous?.binding === binding ? previous : {binding, key: newRequestId()};
        pending.attempts.set(entryId, attempt);
        const result = await crmCall(project, 'crm_entries_update', {...args, idempotency_key: attempt.key});
        revision = result.table.revision; pending.baseRevision = revision; pending.edits.delete(entryId); pending.attempts.delete(entryId);
        const shown = changes.cells && entries.find(entry => entry.id === entryId);
        if (shown) shown.local_cells = {...(shown.local_cells || shown.cells), ...changes.cells};     // seen also when a later edit fails
        adopt(result.table);
      }
      drafts.delete(draftKey); editingCell = null;
    } catch (failure) {
      // Every unsaved edit stays in the draft; a stale table offers to refresh the base while retaining the draft.
      failed = true;
      if (accessLost(failure) || sourceGone(failure)) { saving = false; return invalidate(); }
      if (crmConflict(failure)) {
        fail(failure, 'Changed since you opened it. Your edits are kept. Reload the latest table to continue.');
        const reload = crmButton('Reload latest table', 'quiet', 'Reload latest'); reload.onclick = async () => { await reloadTable(); if (draft()) draft().baseRevision = current.revision; error.hidden = true; await load(); };
        error.append(' ', reload);
      } else fail(failure);
    } finally { saving = false; }
    if (alive) { if (failed) paint(); else await load(); }
  }
  // Wiring
  function build() {
    host.replaceChildren();
    host.classList.add('crm-table');
    host.innerHTML = `<header class="crm-header"><div class="crm-heading"><h2 class="crm-title">${esc(current.title || '')}</h2><span class="crm-record-count" data-crm-count></span></div>
      ${current.description ? `<details class="crm-description"><summary>About this CRM</summary><p>${esc(current.description)}</p></details>` : ''}
      <div class="crm-tools">${searchField({placeholder: "Search records", className: "crm-search-label", attrs: {"data-crm-query": true}})}
      <details class="crm-options"><summary aria-label="CRM view options" title="View options">⋯</summary><div class="crm-options-body">
        <label><input type="checkbox" data-crm-archived>Show archived records</label>
        <label><input type="checkbox" data-crm-removed>Show removed entries</label>
        <fieldset><legend>Leading fields</legend><p>Choose up to two to show first.</p>${availableColumns().map(column => `<label><input type="checkbox" data-crm-leading="${esc(column.id)}" ${(leadingColumns ?? availableColumns().slice(0,2).map(item => item.id)).includes(column.id) ? 'checked' : ''}>${esc(column.name)}</label>`).join('')}</fieldset>
      </div></details></div></header>
    <p class="data-error" data-crm-error role="alert" hidden></p>
    <div class="data-grid-wrap crm-grid-wrap"><table class="data-grid crm-grid"><thead></thead><tbody></tbody></table></div>
    <p class="data-empty muted" data-crm-empty role="status" hidden></p>
    <footer class="data-footer"><span data-crm-status role="status" aria-live="polite"></span><button type="button" class="btn crm-undo" data-crm-undo hidden>Undo</button><button type="button" class="btn" data-crm-more hidden>Load more</button>
      <div class="crm-draft-actions" data-crm-draft hidden><button type="button" class="btn" data-crm-discard>Discard</button><button type="button" class="btn primary" data-crm-save>Save</button></div></footer>`;
    error = $q('[data-crm-error]'); tbody = host.querySelector('tbody'); empty = $q('[data-crm-empty]');
    $q('[data-crm-query]').oninput = event => { view.query = event.target.value.trim(); clearTimeout(timer); timer = setTimeout(() => { if (alive) load(); }, 300); };
    $q('[data-crm-archived]').onchange = event => { view.archived = event.target.checked; load(); };
    $q('[data-crm-removed]').onchange = event => { view.removed = event.target.checked; load(); };
    $q('[data-crm-more]').onclick = () => load(true);
    $q('[data-crm-save]').onclick = save;
    $q('[data-crm-discard]').onclick = discard;
    host.querySelectorAll('[data-crm-leading]').forEach(box => { box.onchange = () => {
      const selected = [...host.querySelectorAll('[data-crm-leading]:checked')];
      if (selected.length > 2) { box.checked = false; return; }
      leadingColumns = selected.map(input => input.dataset.crmLeading);
      try { localStorage.setItem(columnKey, JSON.stringify(leadingColumns)); } catch (_) {}
      paint();
    }; });
    paintHead();
  }
  function discard() { editingCell = null; drafts.delete(draftKey); if (alive && !unavailable) void load(); }
  build(); void load();
  return {dirty, refresh, discard, save: async () => { await save(); return !dirty() && !unavailable; },
    dispose() { alive = false; generation++; clearTimeout(timer); host.removeEventListener('click', sortClick); host.replaceChildren(); }};
}
