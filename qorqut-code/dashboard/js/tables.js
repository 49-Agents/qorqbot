// Tables: the list that Focus opens (tablesListMount), Export CSV, and the older screen with the row and column editors.
// Shared project tables and original data uploads use the same operations as MCP.
// Global tables are the same view over the same operations in their own namespace:
// `project === null` names Global everywhere below; it is never a project and has no uploads.
let _data = {scope: null, project: null, mode: 'tables', selected: null, table: null, rows: [], cursor: null, query: '', order: '', descending: false, archived: false};
let _dataGeneration = 0, _dataDetail = 0;
// Keep drafts when navigating away; only Save writes them to the service.
const _dataDrafts = new Map();
const dataDraftKey = () => JSON.stringify([_data.scope, _data.project, _data.selected]);
const dataDraft = () => _dataDrafts.get(dataDraftKey());
window.addEventListener('beforeunload', event => {
  if (_dataDrafts.size) { event.preventDefault(); event.returnValue = ''; }
});
const dataCall = async (project, op, args = {}) => coreData(project === null
  ? await post(`/root/operations/${op}`, {scope: 'global', ...args})
  : await post(`/project/${encodeURIComponent(project)}/operations/${op}`, args));
const dataGlobal = () => state.scope === 'global';
const dataTarget = () => dataGlobal() ? null : state.project;
const dataView = () => dataGlobal() ? state.globalTab === 'tables' : state.tab === 'context' && state.ctx === '_tables';
const dataContainer = () => document.querySelector(!dataGlobal() && state.tab === 'context' ? '#ctxembedded' : '#content');
const dataInScope = project => project === null ? dataGlobal() : state.scope === 'project' && state.project === project;
const dataActive = (project, node) => dataInScope(project) && dataView() && node?.isConnected;
const dataIconButton = (id, label, icon) => `<button class="data-icon" type="button" id="${id}" title="${esc(label)}" aria-label="${esc(label)}">${icon}</button>`;
const dataValue = value => value == null ? '' : typeof value === 'object' ? JSON.stringify(value) : String(value);
const dataCell = (row, key) => row && Object.hasOwn(row.cells, key) ? row.cells[key] : null;
const dataDownload = (project, id) => `/api/project/${encodeURIComponent(project)}/data-uploads/${encodeURIComponent(id)}/download`;
// The standalone read-only page for one table; Global tables carry no project_id.
const dataViewLink = (project, tableId) => {
  const projectRow = project === null ? null : state.projects.find(entry => entry.slug === project);
  if (project !== null && !projectRow) return null;
  return `${location.origin}/tables/view?table_id=${encodeURIComponent(tableId)}${projectRow ? `&project_id=${encodeURIComponent(projectRow.id)}` : ''}`;
};
// Move to project: a project's own table only (a Global table never moves). The list reloads once the move is confirmed.
const dataMoveButton = project => project === null || typeof recordMoveOpen !== 'function' ? '' : dataIconButton('data-move', 'Move to project…', RECORD_MOVE_ICON);
const dataMoveBind = (root, project, table) => {
  const button = root.querySelector('#data-move'); if (!button) return;
  const projectRow = state.projects.find(entry => entry.slug === project);
  button.onclick = () => recordMoveOpen({kind: 'table', record: {id: table.id, title: table.title}, sourceSlug: project,
    sourceProjectId: projectRow?.id || projectRow?.project_id, onMoved: () => { _crmMount?.dispose?.(); _crmMount = null; dataBack(); }});
};
const dataSettingsIcon = NAV_SETTINGS_ICON;

async function renderTables(container) {
  const project = dataTarget(), scope = project === null ? 'global' : 'project', generation = ++_dataGeneration;
  const view = scope === 'global' ? 'global-tables' : state.tab;
  const entering = _data.scope !== scope || _data.project !== project || _data.view !== view;
  ++_dataDetail;
  if (_data.scope !== scope || _data.project !== project) _data = {scope, project, mode: 'tables', selected: null, table: null, rows: [], cursor: null, query: '', order: '', descending: false, archived: false};
  if (entering) { _data.selected = null; _data.mode = 'tables'; }
  _data.view = view;
  if (scope === 'global') _data.mode = 'tables';
  container.innerHTML = `<section class="data-workspace${scope === 'global' ? ' data-global' : ''}"><header class="data-top">${scope === 'global' ? '' : `<div class="data-modes">${['tables','uploads'].map(mode=>`<button class="data-icon" type="button" data-data-mode="${mode}" aria-label="${mode==='tables'?'Tables':'Data uploads'}" title="${mode==='tables'?'Tables':'Data uploads'}" aria-pressed="${_data.mode===mode}">${aicon(mode==='tables'?'database':'archive','currentColor',18)}</button>`).join('')}</div>`}${dataIconButton('data-new', _data.mode === 'tables' ? 'New table' : 'Upload data', _data.mode === 'tables' ? SVG_TPLUS : ICO_UPLOAD)}${dataIconButton('data-refresh', 'Refresh', aicon('refresh-cw', 'currentColor', 18))}<span class="data-spacer"></span><label class="data-search"><input class="inp" id="data-search" type="search" aria-label="${scope === 'global' ? 'Search tables' : 'Search tables and data uploads'}" placeholder="Search"></label></header><p class="data-error" id="data-error" role="status" hidden></p><div class="data-layout"><aside class="data-list">${_data.mode === 'tables' ? `<label class="data-archived"><input type="checkbox" id="data-archived" ${_data.archived ? 'checked' : ''}>Archived</label>` : ''}<div id="data-items"></div><button type="button" class="btn-line btn-sm" id="data-list-more" hidden>Load more</button></aside><section class="data-detail" id="data-detail"><p class="muted data-empty">${_data.mode === 'tables' ? 'No table selected' : 'No upload selected'}</p></section></div></section>`;
  container.querySelectorAll('[data-data-mode]').forEach(button => button.onclick = () => { _data.mode = button.dataset.dataMode; _data.selected = null; _data.table = null; agentWorkspaceReportParent({table: '', mode: _data.mode}); renderTables(container); });
  const create=container.querySelector('#data-new');
  if(_data.mode === 'tables') create.onclick = () => dataTableEditor();
  else create.remove();
  container.querySelector('#data-refresh').onclick = () => renderTables(container);
  const search = container.querySelector('#data-search');
  if (_data.mode === 'tables') container.querySelector('#data-new').hidden = true;
  if (_data.mode === 'tables') container.querySelector('#data-new').disabled = true;
  let timer, listCursor = null, listGeneration = 0;
  const load = async (append = false) => {
    const sequence = ++listGeneration, mode = _data.mode;
    try {
      const result = await dataCall(project, mode === 'tables' ? 'tables_list' : 'data_uploads_list', {limit: 50, ...(search.value.trim() ? {query: search.value.trim()} : {}), ...(mode === 'tables' ? {include_archived: _data.archived} : {}), ...(append && listCursor ? {cursor: listCursor} : {})});
      if (!dataActive(project, container) || generation !== _dataGeneration || sequence !== listGeneration) return;
      if (mode === 'tables') container.querySelector('#data-new').disabled = false;
      const list = container.querySelector('#data-items');
      if (!append) list.innerHTML = '';
      for (const item of result.items) {
        const button = document.createElement('button'); button.type = 'button'; button.className = 'data-item'; button.dataset.id = item.id;
        button.innerHTML = `<strong>${esc(mode === 'tables' ? item.title : item.metadata.filename)}</strong><span>${esc(mode === 'tables' ? `${item.table_kind === 'crm' ? 'CRM · ' : ''}${item.row_count} ${item.table_kind === 'crm' ? 'entries' : 'rows'}${item.archived ? ' · Archived' : ''}` : fmtBytes(item.metadata.size))}</span>`;
        button.onclick = () => mode === 'tables' ? dataOpenTable(item.id) : dataOpenUpload(item.id);
        list.appendChild(button);
      }
      if (!list.children.length) list.innerHTML = '<p class="data-empty muted">No results</p>';
      listCursor = result.next_cursor; container.querySelector('#data-list-more').hidden = !listCursor;
      if (_data.selected && !append) await (mode === 'tables' ? dataOpenTable(_data.selected) : dataOpenUpload(_data.selected));
    } catch (error) { if (dataActive(project, container) && generation === _dataGeneration) dataError(error); }
  };
  search.oninput = () => { clearTimeout(timer); timer = setTimeout(() => { if (dataActive(project, search)) load(); }, 200); };
  const archived = container.querySelector('#data-archived'); if (archived) archived.onchange = () => { _data.archived = archived.checked; load(); };
  container.querySelector('#data-list-more').onclick = () => load(true);
  await load();
}

function dataError(error) {
  const node = document.querySelector('#data-error'); if (node) { node.hidden = false; node.textContent = error.message || String(error); }
}
function dataSelect(id) {
  _data.selected = id;
  agentWorkspaceReportParent({table: id, mode: _data.mode});
  document.querySelectorAll('.data-item').forEach(node => node.classList.toggle('on', node.dataset.id === id));
  document.querySelector('.data-workspace')?.classList.add('has-selection');
}
function dataBack() { _data.selected = null; agentWorkspaceReportParent({table: '', mode: _data.mode}); ++_dataDetail; document.querySelector('.data-workspace')?.classList.remove('has-selection'); }

async function dataOpenTable(id, append = false) {
  const project = dataTarget(), panel = document.querySelector('#data-detail'), generation = ++_dataDetail;
  if (!panel) return;
  if (_data.selected !== id) {
    _data.query = ''; _data.order = ''; _data.descending = false;
    panel.innerHTML = '<p class="data-empty muted">Loading...</p>';
  }
  dataSelect(id);
  try {
    const draft = dataDraft();
    const result = draft && !draft.crm ? {table: draft.table} : await dataCall(project, 'tables_get', {table_id: id});
    if (crmIsCrm(result.table)) { dataOpenCrm(panel, result.table, id, project, generation); return; }
    const found = draft ? {items: draft.rows, table_revision: draft.table.revision, next_cursor: draft.cursor} : await dataCall(project, 'tables_rows_list', {table_id: id, limit: 50, ...dataFilter(), ...(append && _data.cursor ? {cursor: _data.cursor} : {})});
    if (!dataActive(project, panel) || generation !== _dataDetail || _data.selected !== id) return;
    if (found.table_revision !== result.table.revision) throw new Error('Table changed while loading. Refresh to read the current version.');
    document.querySelector('#data-error').hidden = true;
    _data.table = result.table; _data.rows = append && !draft ? [..._data.rows, ...found.items] : found.items; _data.cursor = found.next_cursor;
    const search = panel.querySelector('#data-row-query');
    const caret = search && document.activeElement === search ? [search.selectionStart, search.selectionEnd] : null;
    const table = result.table;
    const listed = document.querySelector(`.data-item[data-id="${id}"]`);
    if (listed) {
      listed.querySelector('strong').textContent = table.title;
      listed.querySelector('span').textContent = `${table.row_count} rows${table.archived ? ' · Archived' : ''}`;
    }
    _crmMount?.dispose(); _crmMount = null;
    panel.innerHTML = `<header class="data-heading">${dataIconButton('data-back', 'Back to tables', aicon('arrow-left', 'currentColor', 18))}<h1>${esc(table.title)}</h1><span class="data-spacer"></span>${dataViewLink(project, id) ? dataIconButton('data-copy-link', 'Copy link', '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/></svg>') : ''}${dataIconButton('data-export', 'Export CSV', dataExportIcon)}${dataMoveButton(project)}${dataIconButton('data-edit-table', 'Edit table and columns', dataSettingsIcon)}</header>${table.description ? `<p class="data-description">${esc(table.description)}</p>` : ''}${project === null ? '' : '<div id="data-work"></div>'}<div class="data-row-tools"><label>Search rows<input type="search" id="data-row-query" class="inp" value="${esc(_data.query)}"></label><span class="data-spacer"></span><div id="data-draft-actions" hidden><button type="button" class="btn-sm" id="data-discard">Discard</button><button type="button" class="btn-main btn-sm" id="data-save">Save</button></div>${dataIconButton('data-row-delete', 'Remove selected rows', SVG_X)}${dataIconButton('data-row-new', 'Add row', SVG_TPLUS)}</div><div class="data-grid-wrap"><table class="data-grid"><thead><tr><th class="data-check"><input type="checkbox" id="data-select-all" aria-label="Select visible rows"></th>${table.columns.map(column => `<th><button type="button" data-sort="${column.id}" ${column.type === 'json' ? 'disabled' : ''}>${esc(column.name)}${_data.order === column.id ? (_data.descending ? ' ↓' : ' ↑') : ''}</button></th>`).join('')}</tr></thead><tbody></tbody></table></div><footer class="data-footer"><span id="data-row-count"></span><button type="button" class="btn-line btn-sm" id="data-more" ${_data.cursor ? '' : 'hidden'}>Load more</button></footer>`;
    panel.querySelector('#data-back').onclick = dataBack;
    panel.querySelector('#data-edit-table').onclick = () => dataTableEditor(table);
    dataMoveBind(panel, project, table);
    panel.querySelector('#data-export').onclick = event => dataExportCsv(project, table, event.currentTarget, dataFilter());
    const copy = panel.querySelector('#data-copy-link');
    if (copy) copy.onclick = () => { void copyFrom(copy, dataViewLink(project, table.id)); };
    panel.querySelector('#data-row-new').disabled = table.archived;
    panel.querySelector('#data-row-new').onclick = () => {
      const draft = dataStartDraft(), row = {id: newRequestId(), cells: {}, position: table.row_count + draft.added.size};
      draft.added.set(row.id, row); dataRenderRows();
      panel.querySelector(`[data-row="${row.id}"] .data-cell`)?.click();
    };
    panel.querySelector('#data-save').onclick = dataSaveRows;
    panel.querySelector('#data-discard').onclick = () => { _dataDrafts.delete(dataDraftKey()); panel.innerHTML = '<p class="data-empty muted">Loading...</p>'; dataOpenTable(id); };
    panel.querySelector('#data-more').onclick = () => dataOpenTable(id, true);
    let timer;
    const query = panel.querySelector('#data-row-query');
    if (caret) { query.focus(); query.setSelectionRange(...caret); }
    query.oninput = () => {
      _data.query = query.value; ++_dataDetail;
      clearTimeout(timer);
      timer = setTimeout(() => { if (dataActive(project, query) && _data.selected === id) dataOpenTable(id); }, 350);
    };
    panel.querySelectorAll('[data-sort]').forEach(button => button.onclick = () => { _data.descending = _data.order === button.dataset.sort && !_data.descending; _data.order = button.dataset.sort; dataOpenTable(id); });
    panel.querySelector('#data-row-delete').onclick = () => {
      const ids = [...panel.querySelectorAll('[data-row-select]:checked')].map(node => node.dataset.rowSelect), draft = dataStartDraft();
      for (const rowId of ids) { if (!draft.added.delete(rowId)) draft.deleted.add(rowId); draft.edits.delete(rowId); }
      dataRenderRows();
    };
    dataRenderRows();
    if (project !== null) workRelatedChips(panel.querySelector('#data-work'), project, 'data_tables', id);
  } catch (error) { if (dataActive(project, panel) && generation === _dataDetail) dataError(error); }
}

// ---- CSV export
// Every saved row of a Table, read page by page through the same read operations the grid uses, with the grid's search and sort
// (`filter`: {query, order_by, descending}); unsaved edits are not included. Nothing is stored or sent anywhere: the file is
// built in this browser.
const dataExportIcon = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 4v11M7.5 10.5 12 15l4.5-4.5M5 19h14"/></svg>';
const DATA_EXPORT_PAGES = 2000;
// Text that a spreadsheet would run as a formula is kept as text; numbers and booleans are written as they are.
function dataCsvCell(value) {
  let text = dataValue(value);
  if (typeof value === 'string' && /^[=+\-@\t\r]/.test(text)) text = "'" + text;
  return /[",\r\n]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
}
const dataCsv = (header, rows) => '\ufeff' + [header, ...rows].map(line => line.map(dataCsvCell).join(',')).join('\r\n') + '\r\n';
const dataCsvName = title => (String(title || '').trim().replace(/[^\p{L}\p{N}]+/gu, '-').replace(/^-+|-+$/g, '').slice(0, 80) || 'table') + '.csv';
// The search and sort of the older screen.
const dataFilter = () => ({...(_data.query ? {query: _data.query} : {}), ...(_data.order ? {order_by: _data.order, descending: _data.descending} : {})});
async function dataCsvRows(project, table, filter) {
  const crm = crmIsCrm(table), rows = [];
  let cursor = null;
  for (let page = 0; page < DATA_EXPORT_PAGES; page++) {
    const found = crm
      ? await crmCall(project, 'crm_entries_list', {table_id: table.id, limit: CRM_PAGE, include_archived: false, include_removed: false, ...filter, ...(cursor ? {cursor} : {})})
      : await dataCall(project, 'tables_rows_list', {table_id: table.id, limit: 50, ...filter, ...(cursor ? {cursor} : {})});
    if (found.table_revision != null && found.table_revision !== table.revision) throw new Error('The table changed during the export. Open it again and export once more.');
    for (const item of found.items || []) {
      if (crm) rows.push([crmStageName(table, item.stage_id), ...table.columns.map(column =>
        item.local_cells && Object.hasOwn(item.local_cells, column.id) ? item.local_cells[column.id] : item.cells?.[column.id])]);
      else rows.push(table.columns.map(column => dataCell(item, column.id)));
    }
    cursor = found.next_cursor || null;
    if (!cursor) return rows;
  }
  throw new Error('This table is too large to export here.');
}
async function dataExportCsv(project, table, button, filter = {}) {
  if (!table || button.disabled) return;
  button.disabled = true;
  try {
    const rows = await dataCsvRows(project, table, filter);
    const header = [...(crmIsCrm(table) ? ['Stage'] : []), ...table.columns.map(column => column.name)];
    const url = URL.createObjectURL(new Blob([dataCsv(header, rows)], {type: 'text/csv;charset=utf-8'}));
    const link = document.createElement('a');
    link.href = url; link.download = dataCsvName(table.title); link.hidden = true;
    document.body.append(link); link.click(); link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    say(`Exported ${rows.length} ${rows.length === 1 ? 'row' : 'rows'}${dataDraft() ? '. Unsaved changes are not included' : ''}.`, {at: button});
  } catch (error) { say(`Not exported. ${uiFailure(error)}`, {at: button, error: true}); }
  finally { button.disabled = false; }
}

// A CRM keeps the Tables back/link/settings controls; its headline and rows live in the CRM mount.
let _crmMount = null;
// The left list shows a CRM's current title, entry count and archive state whenever the open Table's metadata changes.
function dataCrmListed(table) {
  const listed = document.querySelector(`.data-item[data-id="${table.id}"]`);
  if (!listed) return;
  listed.querySelector('strong').textContent = table.title;
  listed.querySelector('span').textContent = `CRM · ${table.row_count} entries${table.archived ? ' · Archived' : ''}`;
}
// The outer navigation, related-work area and actions of an open CRM. Called with null while the Table is
// unavailable (nothing from it remains rendered) and again with fresh metadata once access is read successfully.
function dataCrmChrome(panel, table, id, project) {
  const chrome = panel.querySelector('.crm-chrome');
  const back = dataIconButton('data-back', 'Back to tables', aicon('arrow-left', 'currentColor', 18));
  if (!table) chrome.innerHTML = `<header class="data-heading">${back}<h1>Table unavailable</h1></header>`;
  else chrome.innerHTML = `<header class="data-heading">${back}<span class="data-spacer"></span>${dataViewLink(project, id) ? dataIconButton('data-copy-link', 'Copy link', '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 14a4 4 0 0 1 5.7 0l3-3a4 4 0 0 1-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/></svg>') : ''}${dataIconButton('data-export', 'Export CSV', dataExportIcon)}${dataMoveButton(project)}${dataIconButton('data-edit-table', 'Edit table, stages and columns', dataSettingsIcon)}</header>${table.archived ? '<p class="data-description muted">Archived table: entries and columns are read only. Linked records stay editable.</p>' : ''}${project === null ? '' : '<div id="data-work"></div>'}`;
  chrome.querySelector('#data-back').onclick = () => { _crmMount?.dispose(); _crmMount = null; dataBack(); };
  if (!table) return;
  chrome.querySelector('#data-edit-table').onclick = () => dataTableEditor(_data.table);
  dataMoveBind(chrome, project, table);
  chrome.querySelector('#data-export').onclick = event => dataExportCsv(project, _data.table || table, event.currentTarget);
  const copy = chrome.querySelector('#data-copy-link');
  if (copy) copy.onclick = () => { void copyFrom(copy, dataViewLink(project, table.id)); };
  if (project !== null) workRelatedChips(chrome.querySelector('#data-work'), project, 'data_tables', id);
}
function dataOpenCrm(panel, table, id, project, generation) {
  if (!dataActive(project, panel) || generation !== _dataDetail || _data.selected !== id) return;
  _crmMount?.dispose(); _crmMount = null;
  document.querySelector('#data-error').hidden = true;
  _data.table = table; _data.rows = []; _data.cursor = null;
  dataCrmListed(table);
  panel.innerHTML = '<div class="crm-chrome"></div><div class="crm-host"></div>';
  dataCrmChrome(panel, table, id, project);
  _crmMount = crmTableMount(panel.querySelector('.crm-host'), {project, table, draftKey: dataDraftKey(), drafts: _dataDrafts,
    isActive: () => dataActive(project, panel) && _data.selected === id,
    onTable: next => {
      // Only the Table that is shown may update the outer Table reference used by Settings.
      if (_data.selected !== id || next.id !== id) return;
      _data.table = next; dataCrmListed(next);
    },
    onUnavailable: () => {
      // Lost access: no title, description, related labels, actions or list label of the Table remain, and it is no longer the active reference.
      _data.table = {id, title: '', columns: [], archived: true, unavailable: true};
      dataCrmChrome(panel, null, id, project);
      const listed = document.querySelector(`.data-item[data-id="${id}"]`);
      if (listed) { listed.querySelector('strong').textContent = 'Table unavailable'; listed.querySelector('span').textContent = ''; }
    },
    onAvailable: fresh => { if (_data.selected !== id) return; _data.table = fresh; dataCrmListed(fresh); dataCrmChrome(panel, fresh, id, project); } });
}

function dataStartDraft() {
  let draft = dataDraft();
  if (!draft) {
    ++_dataDetail;
    draft = {table: _data.table, rows: _data.rows, cursor: _data.cursor, edits: new Map(), added: new Map(), deleted: new Set(), saving: false};
    _dataDrafts.set(dataDraftKey(), draft);
  }
  return draft;
}

function dataSyncDraft() {
  const panel = document.querySelector('#data-detail'), draft = dataDraft();
  const dirty = !!draft && !!(draft.edits.size || draft.added.size || draft.deleted.size);
  if (draft && !dirty) _dataDrafts.delete(dataDraftKey());
  panel.querySelector('#data-draft-actions').hidden = !dirty;
  panel.querySelectorAll('#data-save, #data-discard, #data-row-new, .data-cell, .data-cell-input').forEach(node => { node.disabled = !!draft?.saving || _data.table.archived || node.dataset.readonly === 'true'; });
  panel.querySelectorAll('#data-row-query, #data-more, #data-edit-table').forEach(node => { node.disabled = dirty; });
  panel.querySelectorAll('[data-sort]').forEach(node => { node.disabled = dirty || _data.table.columns.find(column => column.id === node.dataset.sort).type === 'json'; });
  panel.querySelector('#data-row-delete').disabled = !!draft?.saving || _data.table.archived || !panel.querySelector('[data-row-select]:checked');
  panel.querySelector('#data-save').textContent = draft?.saving ? 'Saving...' : 'Save';
}

function dataRenderRows() {
  const panel = document.querySelector('#data-detail'), table = _data.table, draft = dataDraft();
  const rows = [..._data.rows, ...(draft?.added.values() || [])].filter(row => !draft?.deleted.has(row.id));
  const body = panel.querySelector('tbody');
  body.innerHTML = rows.map(row => `<tr data-row="${row.id}"><td class="data-check"><input type="checkbox" data-row-select="${row.id}" aria-label="Select row ${row.position + 1}" ${table.append_only && !draft?.added.has(row.id) ? 'disabled' : ''}></td>${table.columns.map(column => `<td data-column="${column.id}"></td>`).join('')}</tr>`).join('');
  let empty = panel.querySelector('#data-empty-rows');
  if (!empty) { empty = document.createElement('p'); empty.id = 'data-empty-rows'; empty.className = 'data-empty muted'; empty.textContent = 'No rows'; body.closest('table').after(empty); }
  empty.hidden = rows.length > 0;
  for (const row of rows) for (const column of table.columns) {
    const cell = body.querySelector(`[data-row="${row.id}"] [data-column="${column.id}"]`);
    dataRenderCell(cell, row, column);
  }
  panel.querySelector('#data-row-count').textContent = `${rows.length} of ${table.row_count + (draft?.added.size || 0) - (draft?.deleted.size || 0)} rows`;
  body.querySelectorAll('[data-row-select]').forEach(node => { node.onchange = dataSyncDraft; });
  const all = panel.querySelector('#data-select-all'); all.checked = false;
  all.disabled = table.append_only && !draft?.added.size;
  all.onchange = () => { body.querySelectorAll('[data-row-select]:not(:disabled)').forEach(node => { node.checked = all.checked; }); dataSyncDraft(); };
  dataSyncDraft();
}

function dataRenderCell(cell, row, column, editing = false) {
  if (editing) ++_dataDetail;
  const edits = dataDraft()?.edits.get(row.id), changed = edits?.has(column.id);
  const value = changed ? edits.get(column.id) : dataCell(row, column.id);
  cell.classList.toggle('data-modified', !!changed);
  if (column.type !== 'boolean' && (editing || changed)) {
    const input = document.createElement(column.type === 'text' || column.type === 'json' ? 'textarea' : 'input');
    input.className = 'data-cell-input'; input.dataset.cellInput = column.id;
    input.setAttribute('aria-label', column.name);
    if (input.tagName === 'INPUT') { input.type = column.type; if (column.type === 'number') input.step = 'any'; }
    const original = column.type === 'json' && dataCell(row, column.id) != null ? JSON.stringify(dataCell(row, column.id)) : dataValue(dataCell(row, column.id));
    input.value = changed ? dataValue(value) : original;
    input.oninput = () => {
      const draft = dataStartDraft();
      const values = draft.edits.get(row.id) || new Map();
      if (input.value === original && !input.validity.badInput) values.delete(column.id);
      else values.set(column.id, input.validity.badInput ? `Invalid ${column.type}` : input.value);
      if (values.size) draft.edits.set(row.id, values); else draft.edits.delete(row.id);
      input.setCustomValidity('');
      try { dataParseCell(input.value, column, input); } catch (error) { input.setCustomValidity(error.message); }
      cell.classList.toggle('data-modified', values.has(column.id)); dataSyncDraft();
    };
    input.onblur = () => { if (!dataDraft()?.edits.get(row.id)?.has(column.id)) dataRenderCell(cell, row, column); };
    input.onkeydown = event => {
      if (event.key === 'Escape') {
        const draft = dataDraft(), values = draft?.edits.get(row.id);
        values?.delete(column.id); if (values && !values.size) draft.edits.delete(row.id);
        dataRenderCell(cell, row, column); dataSyncDraft(); cell.querySelector('button').focus();
      } else if (event.key === 'Enter' && input.tagName === 'INPUT') input.blur();
    };
    cell.replaceChildren(input);
    if (editing) input.focus();
    return;
  }
  const button = document.createElement('button'); button.type = 'button'; button.className = 'data-cell';
  button.dataset.readonly = String(!!(_data.table.append_only && !dataDraft()?.added.has(row.id)) || (_data.table.readonly_columns || []).includes(column.id)
    || (!dataDraft()?.added.has(row.id) && (_data.table.identity_columns || []).includes(column.id)));
  button.disabled = _data.table.archived || !!dataDraft()?.saving || button.dataset.readonly === 'true';
  button.title = `${column.name}: ${dataValue(value).slice(0, 1000)}`;
  if (column.type === 'boolean') {
    button.setAttribute('role', 'checkbox'); button.setAttribute('aria-checked', value == null ? 'mixed' : String(value));
    button.setAttribute('aria-label', column.name);
    const checkbox = document.createElement('input'); checkbox.type = 'checkbox'; checkbox.tabIndex = -1;
    checkbox.setAttribute('aria-hidden', 'true'); checkbox.checked = value === true; checkbox.indeterminate = value == null;
    button.appendChild(checkbox);
    button.onclick = () => {
      const draft = dataStartDraft(), values = draft.edits.get(row.id) || new Map(), next = value !== true;
      if (next === dataCell(row, column.id)) values.delete(column.id); else values.set(column.id, next);
      if (values.size) draft.edits.set(row.id, values); else draft.edits.delete(row.id);
      dataRenderCell(cell, row, column); dataSyncDraft(); cell.querySelector('button').focus();
    };
  } else {
    button.textContent = dataValue(value).slice(0, 300) || '-';
    button.onclick = () => dataRenderCell(cell, row, column, true);
  }
  cell.replaceChildren(button);
}

function dataParseCell(value, column, input) {
  if (input && !input.validity.valid) throw new Error(`Enter a valid ${column.type} for ${column.name}.`);
  if (value === '' || value == null) return null;
  if (column.type === 'number') {
    if (!Number.isFinite(Number(value))) throw new Error(`Enter a valid number for ${column.name}.`);
    return Number(value);
  }
  if (column.type === 'json') { try { return JSON.parse(value); } catch (_) { throw new Error(`Enter valid JSON for ${column.name}.`); } }
  if (column.type === 'date' && (!/^\d{4}-\d{2}-\d{2}$/.test(value) || !Number.isFinite(Date.parse(value)) || new Date(value).toISOString().slice(0, 10) !== value)) throw new Error(`Enter a valid date for ${column.name}.`);
  return value;
}

async function dataSaveRows() {
  const project = dataTarget(), id = _data.selected, key = dataDraftKey(), draft = dataDraft(), panel = document.querySelector('#data-detail');
  const visible = () => dataActive(project, document.querySelector('#data-detail')) && _data.mode === 'tables' && _data.selected === id;
  if (!draft || draft.saving) return;
  try {
    document.querySelector('#data-error').hidden = true;
    for (const input of panel.querySelectorAll('.data-cell-input')) if (!input.reportValidity()) return;
    const ids = new Set([...draft.added.keys(), ...draft.edits.keys()]);
    const rows = [...ids].map(rowId => ({...(draft.added.has(rowId) ? {} : {id: rowId}), cells: Object.fromEntries([...(draft.edits.get(rowId) || [])].map(([columnId, value]) => [columnId, dataParseCell(value, draft.table.columns.find(column => column.id === columnId))]))}));
    const args = {table_id: id, expected_revision: draft.table.revision, rows, delete_ids: [...draft.deleted]};
    const binding = JSON.stringify(args);
    if (draft.attempt?.binding !== binding) draft.attempt = {binding, key: newRequestId()};
    draft.saving = true; dataSyncDraft();
    await dataCall(project, 'tables_rows_write', {...args, idempotency_key: draft.attempt.key});
    _dataDrafts.delete(key);
    if (visible()) await dataOpenTable(id);
  } catch (error) {
    if (visible()) dataError(error);
  } finally {
    draft.saving = false;
    if (visible() && document.querySelector('#data-save')) dataSyncDraft();
  }
}

function dataForm(title, body, save, after, project = dataTarget()) {
  let attempt;
  return modal({title: esc(title), body: `<div class="data-form">${body}<p class="data-form-error" role="alert"></p></div>`, width: 680,
    actions: [{label: 'Save', primary: true, onClick: async (close, el) => {
      const button = el.querySelector('.mfoot .primary'); button.disabled = true;
      try {
        const result = await save(el, async (op, args) => {
          const binding = JSON.stringify([op, args]); if (attempt?.binding !== binding) attempt = {binding, key: newRequestId()};
          return dataCall(project, op, {...args, idempotency_key: attempt.key});
        });
        close(); if (dataInScope(project)) await after?.(result);
      } catch (error) { el.querySelector('.data-form-error').textContent = error.message; }
      finally { if (button.isConnected) button.disabled = false; }
    }}]});
}

function dataTableEditor(table = null) {
  // The editor keeps the scope it opened in for rendering and saving, whatever the page shows afterwards.
  const project = dataTarget();
  const kindFixed = table ? (table.table_kind || 'general') : null;
  const columns = (table?.columns || [{id: 'name', name: 'Name', type: 'text'}]).map(column => ({...column}));
  const stages = (table?.crm_config?.stages || []).map(stage => ({...stage}));
  const startCrm = kindFixed === 'crm';
  const editor = dataForm(table ? 'Edit table' : 'New table', `<label>Title<input class="inp" id="data-title" maxlength="200" value="${esc(table?.title || '')}"></label>${table ? `<p class="muted" id="data-kind-fixed">${startCrm ? 'CRM table: its entries are existing records. The kind cannot be changed.' : 'General table'}</p>` : `<label>Kind<select class="inp" id="data-kind"><option value="general">General table</option><option value="crm">CRM (entries are existing records)</option></select></label>`}<label>Description<textarea class="inp" id="data-description">${esc(table?.description || '')}</textarea></label><fieldset id="data-stages-box" ${startCrm ? '' : 'hidden'}><legend>Stages <span class="muted">(optional; independent of Task state)</span></legend><div id="data-stages"></div><button type="button" class="btn-line btn-sm" id="data-stage-add">${SVG_TPLUS}Add stage</button></fieldset><fieldset><legend>Columns</legend><div id="data-columns"></div><button type="button" class="btn-line btn-sm" id="data-column-add">${SVG_TPLUS}Add column</button></fieldset><label>Topics<input class="inp" data-tags="topics" value="${esc((table?.tags.topics || []).join(', '))}"></label>${table ? `<label class="data-binary"><input type="checkbox" id="data-table-archived" ${table.archived ? 'checked' : ''}>Archived</label>` : ''}`, async (el, submit) => {
    const crm = isCrm();
    const stageRows = [...el.querySelectorAll('.data-stage')].map(row => ({id: row.querySelector('[data-field=id]').value.trim(), name: row.querySelector('[data-field=name]').value.trim(), ...(row.querySelector('[data-field=archived]').checked ? {archived: true} : {})}));
    const changes = {title: el.querySelector('#data-title').value.trim(), description: el.querySelector('#data-description').value,
      columns: [...el.querySelectorAll('.data-column')].map(row => ({id: row.querySelector('[data-field=id]').value, name: row.querySelector('[data-field=name]').value, type: row.querySelector('select[aria-label="Column type"]').value,
        ...(crm && row.querySelector('[data-field=source]').value ? {record_field: row.querySelector('[data-field=source]').value === 'fields.' ? 'fields.' + row.querySelector('[data-field=custom]').value.trim() : row.querySelector('[data-field=source]').value} : {})})),
      tags: Object.fromEntries([...el.querySelectorAll('[data-tags]')].map(node => [node.dataset.tags, [...new Set(node.value.split(',').map(value => value.trim()).filter(Boolean))]])),
      ...(crm ? {crm_config: {stages: stageRows}} : {}),
      ...(table ? {archived: el.querySelector('#data-table-archived').checked} : {})};
    return submit(table ? 'tables_update' : 'tables_create', table ? {table_id: table.id, expected_revision: table.revision, changes} : {...changes, ...(crm ? {table_kind: 'crm'} : {})});
  }, async result => { if (dataView()) { _data.selected = result.table.id; _data.mode = 'tables'; await renderTables(dataContainer()); } }, project);
  const root = editor.el, host = root.querySelector('#data-columns'), stageHost = root.querySelector('#data-stages');
  const isCrm = () => kindFixed ? startCrm : root.querySelector('#data-kind').value === 'crm';
  const sourceOptions = value => `<option value="">Local to this table</option>${CRM_RECORD_FIELDS.map(([field, label]) => `<option value="${field}" ${field === value ? 'selected' : ''}>Record: ${esc(label)}</option>`).join('')}<option value="fields." ${value?.startsWith('fields.') ? 'selected' : ''}>Record: custom field…</option>`;
  const add = (column, existing = false) => {
    const row = document.createElement('div'); row.className = 'data-column';
    const custom = column.record_field?.startsWith('fields.') ? column.record_field.slice(7) : '';
    row.innerHTML = `<input class="inp" data-field="id" aria-label="Column ID" value="${esc(column.id)}" ${existing ? 'readonly' : ''}><input class="inp" data-field="name" aria-label="Column name" value="${esc(column.name)}"><select class="inp" aria-label="Column type">${['text','number','boolean','date','json'].map(kind => `<option ${kind === column.type ? 'selected' : ''}>${kind}</option>`).join('')}</select><span class="data-column-crm" ${isCrm() ? '' : 'hidden'}><select class="inp" data-field="source" aria-label="Column source">${sourceOptions(column.record_field)}</select><input class="inp" data-field="custom" aria-label="Custom field id" placeholder="custom field id" value="${esc(custom)}" ${custom || column.record_field === 'fields.' ? '' : 'hidden'}></span><button type="button" class="data-icon" title="Remove column" aria-label="Remove column">${SVG_X}</button>`;
    const source = row.querySelector('[data-field=source]'), type = row.querySelector('select[aria-label="Column type"]');
    source.onchange = () => {
      const known = CRM_RECORD_FIELDS.find(([field]) => field === source.value);
      row.querySelector('[data-field=custom]').hidden = source.value !== 'fields.';
      if (known) { type.value = known[2]; type.disabled = true; } else type.disabled = false;
    };
    if (column.record_field && CRM_RECORD_FIELDS.some(([field]) => field === column.record_field)) type.disabled = true;
    row.querySelector('button').onclick = () => row.remove(); host.appendChild(row);
  };
  const stageSlug = name => name.trim().toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '').replace(/^(\d)/, 's_$1').slice(0, 60);
  const addStage = (stage, existing = false) => {
    const row = document.createElement('div'); row.className = 'data-stage';
    row.innerHTML = `<input class="inp" data-field="name" aria-label="Stage name" maxlength="200" value="${esc(stage.name)}"><input class="inp" data-field="id" aria-label="Stage ID" value="${esc(stage.id)}" ${existing ? 'readonly' : ''}><label class="data-binary"><input type="checkbox" data-field="archived" ${stage.archived ? 'checked' : ''}>Retired</label><button type="button" class="data-icon" title="Remove stage" aria-label="Remove stage">${SVG_X}</button>`;
    const name = row.querySelector('[data-field=name]'), id = row.querySelector('[data-field=id]');
    if (!existing) name.oninput = () => { if (!id.dataset.touched) id.value = stageSlug(name.value); };
    id.oninput = () => { id.dataset.touched = '1'; };
    row.querySelector('button').onclick = () => row.remove(); stageHost.appendChild(row);
  };
  const paintKind = () => {
    const crm = isCrm();
    root.querySelector('#data-stages-box').hidden = !crm;
    host.querySelectorAll('.data-column-crm').forEach(node => { node.hidden = !crm; });
    host.classList.toggle('data-columns-crm', crm);
  };
  columns.forEach(column => add(column, !!table));
  stages.forEach(stage => addStage(stage, true));
  const kind = root.querySelector('#data-kind');
  if (kind) kind.onchange = () => {
    // A new CRM starts from the default columns unless the owner already changed the single starter column.
    const untouched = host.children.length === 1 && host.querySelector('[data-field=id]').value === 'name' && host.querySelector('[data-field=name]').value === 'Name';
    const defaults = host.children.length === CRM_DEFAULT_COLUMNS.length && host.querySelector('[data-field=id]').value === 'record_name';
    if (kind.value === 'crm' && untouched) { host.replaceChildren(); CRM_DEFAULT_COLUMNS.forEach(column => add(column)); }
    else if (kind.value === 'general' && defaults) { host.replaceChildren(); add({id: 'name', name: 'Name', type: 'text'}); }
    paintKind();
  };
  paintKind();
  root.querySelector('#data-stage-add').onclick = () => { addStage({id: '', name: ''}); stageHost.lastChild.querySelector('[data-field=name]').focus(); };
  root.querySelector('#data-column-add').onclick = () => { let n = 1; const ids = [...host.querySelectorAll('[data-field=id]')].map(node => node.value); while (ids.includes('column_' + n)) n++; add({id: 'column_' + n, name: 'Column ' + n, type: 'text'}); paintKind(); };
}

async function dataOpenUpload(id) {
  const project = state.project, panel = document.querySelector('#data-detail'), generation = ++_dataDetail;
  if (!panel) return;
  if (_data.selected !== id) panel.innerHTML = '<p class="data-empty muted">Loading...</p>';
  dataSelect(id);
  try {
    const upload = (await dataCall(project, 'data_uploads_get', {upload_id: id})).upload;
    if (!dataActive(project, panel) || generation !== _dataDetail) return;
    panel.innerHTML = `<header class="data-heading">${dataIconButton('data-back', 'Back to uploads', aicon('arrow-left', 'currentColor', 18))}<h1>${esc(upload.metadata.filename)}</h1></header><p class="data-description">${esc(fmtBytes(upload.metadata.size))} · ${esc(sjDateTime(upload.created_at))}</p><p class="data-description">${esc(upload.metadata.notes || '')}</p><a class="data-download" href="${dataDownload(project, id)}" download>Download original</a><div id="data-upload-work"></div><div class="data-linked-tables">${upload.tables.map(table => `<button type="button" class="btn-line btn-sm" data-linked-table="${table.id}">${esc(table.title)}</button>`).join('')}</div>`;
    panel.querySelector('#data-back').onclick = dataBack;
    workRelatedChips(panel.querySelector('#data-upload-work'), project, 'uploads', id);
    panel.querySelectorAll('[data-linked-table]').forEach(button => button.onclick = () => tablesOpen(project, button.dataset.linkedTable));
  } catch (error) { if (dataActive(project, panel) && generation === _dataDetail) dataError(error); }
}


async function tablesOpen(project, id, mode = 'tables') {
  // A table link opens that table in Focus; without a table it opens the list there.
  const embeddedTables = embeddedAgentPane && embeddedTablesView();
  const inPlace = project != null && state.scope === 'project' && state.project === project && !embeddedTables;
  if (!embeddedTables && !inPlace) {
    if (project != null && !state.projects.some(b => b.slug === project)) { say('This project is unavailable.', {error: true}); return; }
    const link = {scope: project == null ? 'global' : project, id: id || '', mode};
    if (embeddedAgentPane) return window.parent.agentWorkspaceEscape?.({table: link});
    if (!id) return agentOpenRecordReference(RW_TABLES_REF);
    const projectRow=project == null ? null : state.projects.find(b=>b.slug===project);
    return agentOpenRecordReference({type:mode === 'uploads' ? 'reference' : 'table',id,project_id:projectRow ? (projectRow.id || projectRow.project_id) : null,project_slug:project,resource_type:mode === 'uploads' ? 'documents' : 'data_tables'});
  }
  if (project == null) {
    if (!dataGlobal()) await selectGlobal('tables');
    else if (state.globalTab !== 'tables') await goGlobalTab('tables');
    if (!dataGlobal() || state.globalTab !== 'tables') return;
    _data.mode = 'tables'; _data.selected = id;
    await renderTables(dataContainer());
    return;
  }
  if (state.project !== project) return;
  await goTab('tables');
  if (state.project !== project || state.tab !== 'context' || state.ctx !== '_tables') return;
  _data.mode = mode; _data.selected = id;
  await renderTables(dataContainer());
}

// ---- the Tables list
// Every table the owner has: Global's first, then each project's in the sidebar's order. A row opens the table beside a Back
// button. The search runs on the server, over titles and descriptions in every scope.
function tablesListMount(host, {navigate}) {
  let disposed = false, generation = 0, timer = null, query = '', groups = null;
  host.classList.add('record-panel', 'tables-list');
  const tools = elt('div', 'rw-table-tools'); tools.innerHTML = searchField({placeholder: 'Find a table'});
  const body = elt('div');
  host.replaceChildren(tools, body);
  const search = tools.querySelector('input');
  const scopes = () => [null, ...workspaceProjects()];
  const read = (project, cursor = null) => dataCall(project ? project.slug : null, 'tables_list',
    {limit: 50, ...(query ? {query} : {}), ...(cursor ? {cursor} : {})});
  function row(table, project) {
    const line = elt('div', 'rw-project-row'), open = elt('button', 'rw-project-open'); open.type = 'button';
    const icon = elt('span', 'rw-project-icon'); icon.innerHTML = RW_TABLE_ICON;
    const crm = crmIsCrm(table), rows = table.row_count;
    open.append(icon, elt('span', 'rw-project-label', table.title || 'Untitled'),
      elt('span', 'rw-project-state', `${crm ? 'CRM, ' : ''}${rows} ${crm ? (rows === 1 ? 'record' : 'records') : rows === 1 ? 'row' : 'rows'}`));
    if (table.description) open.title = table.description;
    open.onclick = () => { void navigate(rwRecordFromItem({source: {type: 'table', id: table.id, label: table.title, resource_type: 'data_tables',
      project_id: project ? project.id || project.project_id : null, project_slug: project?.slug, project_name: project?.name}})); };
    line.append(open);
    return line;
  }
  function section(group) {
    const box = elt('section'), name = group.project ? workspaceProjectLabel(group.project) : 'Global';
    box.append(elt('h4', '', name), ...group.items.map(table => row(table, group.project)));
    if (group.failed) box.append(stateBlock('failed', `The tables of ${name} could not be loaded.`, {run: () => { void more(group); }}));
    else if (group.cursor) {
      const button = elt('button', 'btn-line btn-sm rw-project-more', 'Load more'); button.type = 'button';
      button.onclick = () => { button.disabled = true; void more(group); };
      box.append(button);
    }
    return box;
  }
  function paint() {
    if (!groups) { body.replaceChildren(stateBlock('loading')); return; }
    const shown = groups.filter(group => group.items.length || group.failed);
    body.replaceChildren(...(shown.length ? shown.map(section)
      : [stateBlock('empty', query ? `No table has “${query}” in its name or description.` : 'No tables yet. Ask Ordubashy to make one.')]));
  }
  async function more(group) {
    const own = generation;
    try {
      const page = await read(group.project, group.cursor);
      if (disposed || own !== generation) return;
      group.items = [...group.items, ...(page.items || [])]; group.cursor = page.next_cursor || null; group.failed = false;
    } catch (_) { if (disposed || own !== generation) return; group.failed = true; }
    paint();
  }
  // All scopes are read before anything changes on screen, a few at a time; a scope that fails says so in its own place.
  async function load() {
    const own = ++generation, found = scopes().map(project => ({project, items: [], cursor: null, failed: false})), queue = [...found];
    paint();
    await Promise.all(Array.from({length: Math.min(4, queue.length)}, async () => {
      while (queue.length && !disposed && own === generation) {
        const group = queue.shift();
        try { const page = await read(group.project); group.items = page.items || []; group.cursor = page.next_cursor || null; }
        catch (_) { group.failed = true; }
      }
    }));
    if (disposed || own !== generation) return;
    groups = found; paint();
  }
  search.oninput = () => {
    clearTimeout(timer);
    timer = setTimeout(() => { if (search.value.trim() !== query) { query = search.value.trim(); void load(); } }, 300);
  };
  void load();
  return {dirty: () => false, hasUnsaved: () => false, onShow: load, dispose() { disposed = true; generation++; clearTimeout(timer); host.replaceChildren(); }};
}
