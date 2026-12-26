// Tables screen, the Tables list and CSV export. `project === null` means Global: no project routes and no uploads.
let _data = {scope: null, project: null, mode: 'tables', selected: null, table: null, rows: [], cursor: null, query: '', order: '', descending: false, archived: false};
let _dataGeneration = 0, _dataDetail = 0;   // screen and detail pane; a bump retires in-flight reads
const _dataDrafts = new Map();
const dataDraftKey = () => JSON.stringify([_data.scope, _data.project, _data.selected]);
const dataDraft = () => _dataDrafts.get(dataDraftKey());
window.addEventListener('beforeunload', event => {
  if (_dataDrafts.size) { event.preventDefault(); event.returnValue = ''; }
});
const dataCall = async (project, op, args = {}) => coreData(project === null ? await post(`/root/operations/${op}`, {scope: 'global', ...args})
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
const dataViewLink = (project, tableId) => {
  const row = project === null ? null : state.projects.find(entry => entry.slug === project);
  if (project !== null && !row) return null;
  return `${location.origin}/tables/view?table_id=${encodeURIComponent(tableId)}${row ? `&project_id=${encodeURIComponent(row.id)}` : ''}`;
};
// A project's own table only; a Global table never moves.
const dataMoveButton = project => project === null || typeof recordMoveOpen !== 'function' ? '' : dataIconButton('data-move', 'Move to project…', RECORD_MOVE_ICON);
const dataMoveBind = (root, project, table) => {
  const button = root.querySelector('#data-move');
  if (!button) return;
  const row = state.projects.find(entry => entry.slug === project);
  button.onclick = () => recordMoveOpen({kind: 'table', record: {id: table.id, title: table.title}, sourceSlug: project,
    sourceProjectId: row?.id || row?.project_id, onMoved: () => { _crmMount?.dispose?.(); _crmMount = null; dataBack(); }});
};
const dataSettingsIcon = NAV_SETTINGS_ICON;

async function renderTables(container) {
  const project = dataTarget(), global = project === null, scope = global ? 'global' : 'project', generation = ++_dataGeneration;
  const view = global ? 'global-tables' : state.tab;
  const entering = _data.scope !== scope || _data.project !== project || _data.view !== view;
  ++_dataDetail;
  if (_data.scope !== scope || _data.project !== project) _data = {scope, project, mode: 'tables', selected: null, table: null, rows: [], cursor: null, query: '', order: '', descending: false, archived: false};
  if (entering) { _data.selected = null; _data.mode = 'tables'; }
  _data.view = view;
  if (global) _data.mode = 'tables';
  const tables = _data.mode === 'tables';
  const modeButton = (mode, label, icon) => `<button class="data-icon" type="button" data-data-mode="${mode}" aria-label="${label}" title="${label}" aria-pressed="${_data.mode === mode}">${aicon(icon, 'currentColor', 18)}</button>`;
  container.innerHTML = `<section class="data-workspace${global ? ' data-global' : ''}"><header class="data-top">`
    + (global ? '' : `<div class="data-modes">${modeButton('tables', 'Tables', 'database')}${modeButton('uploads', 'Data uploads', 'archive')}</div>`)
    + dataIconButton('data-new', tables ? 'New table' : 'Upload data', tables ? SVG_TPLUS : ICO_UPLOAD) + dataIconButton('data-refresh', 'Refresh', aicon('refresh-cw', 'currentColor', 18))
    + `<span class="data-spacer"></span><label class="data-search"><input class="inp" id="data-search" type="search" aria-label="${global ? 'Search tables' : 'Search tables and data uploads'}" placeholder="Search"></label></header>`
    + '<p class="data-error" id="data-error" role="status" hidden></p><div class="data-layout"><aside class="data-list">'
    + (tables ? `<label class="data-archived"><input type="checkbox" id="data-archived" ${_data.archived ? 'checked' : ''}>Archived</label>` : '')
    + '<div id="data-items"></div><button type="button" class="btn-line btn-sm" id="data-list-more" hidden>Load more</button></aside>'
    + `<section class="data-detail" id="data-detail"><p class="muted data-empty">${tables ? 'No table selected' : 'No upload selected'}</p></section></div></section>`;
  const $ = selector => container.querySelector(selector);
  container.querySelectorAll('[data-data-mode]').forEach(button => button.onclick = () => {
    _data.mode = button.dataset.dataMode; _data.selected = _data.table = null;
    agentWorkspaceReportParent({table: '', mode: _data.mode});
    renderTables(container);
  });
  const create = $('#data-new');
  if (tables) create.onclick = () => dataTableEditor(); else create.remove();
  $('#data-refresh').onclick = () => renderTables(container);
  const search = $('#data-search');
  if (tables) Object.assign($('#data-new'), {hidden: true, disabled: true});
  let timer, cursor = null, latest = 0;
  const open = (listing, id) => listing ? dataOpenTable(id) : dataOpenUpload(id);
  const stale = () => !dataActive(project, container) || generation !== _dataGeneration;
  const load = async (append = false) => {
    const sequence = ++latest, listing = _data.mode === 'tables', query = search.value.trim();
    try {
      const result = await dataCall(project, listing ? 'tables_list' : 'data_uploads_list', {limit: 50, ...(query ? {query} : {}),
        ...(listing ? {include_archived: _data.archived} : {}), ...(append && cursor ? {cursor} : {})});
      if (stale() || sequence !== latest) return;
      if (listing) $('#data-new').disabled = false;
      const list = $('#data-items');
      if (!append) list.innerHTML = '';
      for (const item of result.items) {
        const button = document.createElement('button');
        Object.assign(button, {type: 'button', className: 'data-item'});
        button.dataset.id = item.id;
        const crm = item.table_kind === 'crm';
        button.innerHTML = `<strong>${esc(listing ? item.title : item.metadata.filename)}</strong><span>${esc(listing
          ? `${crm ? 'CRM · ' : ''}${item.row_count} ${crm ? 'entries' : 'rows'}${item.archived ? ' · Archived' : ''}` : fmtBytes(item.metadata.size))}</span>`;
        button.onclick = () => open(listing, item.id);
        list.appendChild(button);
      }
      if (!list.children.length) list.innerHTML = '<p class="data-empty muted">No results</p>';
      cursor = result.next_cursor;
      $('#data-list-more').hidden = !cursor;
      if (_data.selected && !append) await open(listing, _data.selected);
    } catch (error) { if (!stale()) dataError(error); }
  };
  search.oninput = () => { clearTimeout(timer); timer = setTimeout(() => { if (dataActive(project, search)) load(); }, 200); };
  const archived = $('#data-archived');
  if (archived) archived.onchange = () => { _data.archived = archived.checked; load(); };
  $('#data-list-more').onclick = () => load(true);
  await load();
}

function dataError(error) {
  const node = document.querySelector('#data-error');
  if (node) { node.hidden = false; node.textContent = error.message || String(error); }
}
function dataSelect(id) {
  _data.selected = id;
  agentWorkspaceReportParent({table: id, mode: _data.mode});
  document.querySelectorAll('.data-item').forEach(node => node.classList.toggle('on', node.dataset.id === id));
  document.querySelector('.data-workspace')?.classList.add('has-selection');
}
function dataBack() {
  _data.selected = null;
  agentWorkspaceReportParent({table: '', mode: _data.mode});
  ++_dataDetail;
  document.querySelector('.data-workspace')?.classList.remove('has-selection');
}

async function dataOpenTable(id, append = false) {
  const project = dataTarget(), panel = document.querySelector('#data-detail'), generation = ++_dataDetail;
  if (!panel) return;
  if (_data.selected !== id) {
    _data.query = _data.order = ''; _data.descending = false;
    panel.innerHTML = '<p class="data-empty muted">Loading...</p>';
  }
  dataSelect(id);
  const stale = () => !dataActive(project, panel) || generation !== _dataDetail;
  try {
    const draft = dataDraft();
    const {table} = draft && !draft.crm ? draft : await dataCall(project, 'tables_get', {table_id: id});
    if (crmIsCrm(table)) return dataOpenCrm(panel, table, id, project, generation);
    const found = draft ? {items: draft.rows, table_revision: draft.table.revision, next_cursor: draft.cursor}
      : await dataCall(project, 'tables_rows_list', {table_id: id, limit: 50, ...dataFilter(), ...(append && _data.cursor ? {cursor: _data.cursor} : {})});
    if (stale() || _data.selected !== id) return;
    if (found.table_revision !== table.revision) throw new Error('Table changed while loading. Refresh to read the current version.');
    document.querySelector('#data-error').hidden = true;
    _data.table = table;
    _data.rows = append && !draft ? [..._data.rows, ...found.items] : found.items;
    _data.cursor = found.next_cursor;
    const search = panel.querySelector('#data-row-query');
    const caret = search && document.activeElement === search ? [search.selectionStart, search.selectionEnd] : null;
    const listed = document.querySelector(`.data-item[data-id="${id}"]`);
    if (listed) {
      listed.querySelector('strong').textContent = table.title;
      listed.querySelector('span').textContent = `${table.row_count} rows${table.archived ? ' · Archived' : ''}`;
    }
    _crmMount?.dispose(); _crmMount = null;
    const arrow = _data.descending ? ' ↓' : ' ↑';
    panel.innerHTML = `<header class="data-heading">${dataIconButton('data-back', 'Back to tables', aicon('arrow-left', 'currentColor', 18))}<h1>${esc(table.title)}</h1><span class="data-spacer"></span>`
      + (dataViewLink(project, id) ? dataIconButton('data-copy-link', 'Copy link', '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/></svg>') : '')
      + `${dataIconButton('data-export', 'Export CSV', dataExportIcon)}${dataMoveButton(project)}${dataIconButton('data-edit-table', 'Edit table and columns', dataSettingsIcon)}</header>`
      + (table.description ? `<p class="data-description">${esc(table.description)}</p>` : '') + (project === null ? '' : '<div id="data-work"></div>')
      + `<div class="data-row-tools"><label>Search rows<input type="search" id="data-row-query" class="inp" value="${esc(_data.query)}"></label><span class="data-spacer"></span>`
      + '<div id="data-draft-actions" hidden><button type="button" class="btn-sm" id="data-discard">Discard</button><button type="button" class="btn-main btn-sm" id="data-save">Save</button></div>'
      + `${dataIconButton('data-row-delete', 'Remove selected rows', SVG_X)}${dataIconButton('data-row-new', 'Add row', SVG_TPLUS)}</div>`
      + '<div class="data-grid-wrap"><table class="data-grid"><thead><tr><th class="data-check"><input type="checkbox" id="data-select-all" aria-label="Select visible rows"></th>'
      + table.columns.map(column => `<th><button type="button" data-sort="${column.id}" ${column.type === 'json' ? 'disabled' : ''}>${esc(column.name)}${_data.order === column.id ? arrow : ''}</button></th>`).join('')
      + `</tr></thead><tbody></tbody></table></div><footer class="data-footer"><span id="data-row-count"></span><button type="button" class="btn-line btn-sm" id="data-more" ${_data.cursor ? '' : 'hidden'}>Load more</button></footer>`;
    const $ = selector => panel.querySelector(selector);
    $('#data-back').onclick = dataBack;
    $('#data-edit-table').onclick = () => dataTableEditor(table);
    dataMoveBind(panel, project, table);
    $('#data-export').onclick = event => dataExportCsv(project, table, event.currentTarget, dataFilter());
    const copy = $('#data-copy-link');
    if (copy) copy.onclick = () => { void copyFrom(copy, dataViewLink(project, table.id)); };
    $('#data-row-new').disabled = table.archived;
    $('#data-row-new').onclick = () => {
      const started = dataStartDraft(), row = {id: newRequestId(), cells: {}, position: table.row_count + started.added.size};
      started.added.set(row.id, row);
      dataRenderRows();
      $(`[data-row="${row.id}"] .data-cell`)?.click();
    };
    $('#data-save').onclick = dataSaveRows;
    $('#data-discard').onclick = () => { _dataDrafts.delete(dataDraftKey()); panel.innerHTML = '<p class="data-empty muted">Loading...</p>'; dataOpenTable(id); };
    $('#data-more').onclick = () => dataOpenTable(id, true);
    let timer;
    const query = $('#data-row-query');
    if (caret) { query.focus(); query.setSelectionRange(...caret); }
    query.oninput = () => {
      _data.query = query.value; ++_dataDetail;
      clearTimeout(timer);
      timer = setTimeout(() => { if (dataActive(project, query) && _data.selected === id) dataOpenTable(id); }, 350);
    };
    panel.querySelectorAll('[data-sort]').forEach(button => button.onclick = () => {
      _data.descending = _data.order === button.dataset.sort && !_data.descending;
      _data.order = button.dataset.sort;
      dataOpenTable(id);
    });
    $('#data-row-delete').onclick = () => {
      const ids = [...panel.querySelectorAll('[data-row-select]:checked')].map(node => node.dataset.rowSelect), started = dataStartDraft();
      for (const rowId of ids) {
        if (!started.added.delete(rowId)) started.deleted.add(rowId);
        started.edits.delete(rowId);
      }
      dataRenderRows();
    };
    dataRenderRows();
    if (project !== null) workRelatedChips($('#data-work'), project, 'data_tables', id);
  } catch (error) { if (!stale()) dataError(error); }
}

const dataExportIcon = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 4v11M7.5 10.5 12 15l4.5-4.5M5 19h14"/></svg>';
const DATA_EXPORT_PAGES = 2000;
// Text a spreadsheet would run as a formula stays text; numbers and booleans are written as they are.
function dataCsvCell(value) {
  let text = dataValue(value);
  if (typeof value === 'string' && /^[=+\-@\t\r]/.test(text)) text = "'" + text;
  return /[",\r\n]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
}
const dataCsv = (header, rows) => '\ufeff' + [header, ...rows].map(line => line.map(dataCsvCell).join(',')).join('\r\n') + '\r\n';
const dataCsvName = title => (String(title || '').trim().replace(/[^\p{L}\p{N}]+/gu, '-').replace(/^-+|-+$/g, '').slice(0, 80) || 'table') + '.csv';
// The search and sort of the Tables screen's grid.
const dataFilter = () => ({...(_data.query ? {query: _data.query} : {}), ...(_data.order ? {order_by: _data.order, descending: _data.descending} : {})});
async function dataCsvRows(project, table, filter) {
  const crm = crmIsCrm(table), rows = [];
  let cursor = null;
  for (let page = 0; page < DATA_EXPORT_PAGES; page++) {
    const rest = {...filter, ...(cursor ? {cursor} : {})};
    const found = crm ? await crmCall(project, 'crm_entries_list', {table_id: table.id, limit: CRM_PAGE, include_archived: false, include_removed: false, ...rest})
      : await dataCall(project, 'tables_rows_list', {table_id: table.id, limit: 50, ...rest});
    if (found.table_revision != null && found.table_revision !== table.revision) throw new Error('The table changed during the export. Open it again and export once more.');
    for (const item of found.items || []) rows.push(crm
      ? [crmStageName(table, item.stage_id), ...table.columns.map(column => item.local_cells && Object.hasOwn(item.local_cells, column.id) ? item.local_cells[column.id] : item.cells?.[column.id])]
      : table.columns.map(column => dataCell(item, column.id)));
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
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    say(`Exported ${rows.length} ${rows.length === 1 ? 'row' : 'rows'}${dataDraft() ? '. Unsaved changes are not included' : ''}.`, {at: button});
  } catch (error) { say(`Not exported. ${uiFailure(error)}`, {at: button, error: true}); }
  finally { button.disabled = false; }
}

let _crmMount = null;
function dataCrmListed(table) {
  const listed = document.querySelector(`.data-item[data-id="${table.id}"]`);
  if (!listed) return;
  listed.querySelector('strong').textContent = table.title;
  listed.querySelector('span').textContent = `CRM · ${table.row_count} entries${table.archived ? ' · Archived' : ''}`;
}
// table null: unavailable, so nothing of it stays rendered.
function dataCrmChrome(panel, table, id, project) {
  const chrome = panel.querySelector('.crm-chrome'), back = dataIconButton('data-back', 'Back to tables', aicon('arrow-left', 'currentColor', 18));
  if (!table) chrome.innerHTML = `<header class="data-heading">${back}<h1>Table unavailable</h1></header>`;
  else chrome.innerHTML = `<header class="data-heading">${back}<span class="data-spacer"></span>`
    + (dataViewLink(project, id) ? dataIconButton('data-copy-link', 'Copy link', '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 14a4 4 0 0 1 5.7 0l3-3a4 4 0 0 1-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/></svg>') : '')
    + `${dataIconButton('data-export', 'Export CSV', dataExportIcon)}${dataMoveButton(project)}${dataIconButton('data-edit-table', 'Edit table, stages and columns', dataSettingsIcon)}</header>`
    + (table.archived ? '<p class="data-description muted">Archived table: entries and columns are read only. Linked records stay editable.</p>' : '')
    + (project === null ? '' : '<div id="data-work"></div>');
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
  const adopt = next => { _data.table = next; dataCrmListed(next); };
  _crmMount = crmTableMount(panel.querySelector('.crm-host'), {project, table, draftKey: dataDraftKey(), drafts: _dataDrafts,
    isActive: () => dataActive(project, panel) && _data.selected === id,
    onTable: next => { if (_data.selected === id && next.id === id) adopt(next); },
    onUnavailable: () => {
      _data.table = {id, title: '', columns: [], archived: true, unavailable: true};
      dataCrmChrome(panel, null, id, project);
      const listed = document.querySelector(`.data-item[data-id="${id}"]`);
      if (listed) { listed.querySelector('strong').textContent = 'Table unavailable'; listed.querySelector('span').textContent = ''; }
    },
    onAvailable: fresh => { if (_data.selected === id) { adopt(fresh); dataCrmChrome(panel, fresh, id, project); } }});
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
  const panel = document.querySelector('#data-detail'), draft = dataDraft(), table = _data.table;
  const dirty = !!draft && !!(draft.edits.size || draft.added.size || draft.deleted.size);
  if (draft && !dirty) _dataDrafts.delete(dataDraftKey());
  const frozen = !!draft?.saving || table.archived;
  const disable = (selector, value) => panel.querySelectorAll(selector).forEach(node => { node.disabled = value(node); });
  panel.querySelector('#data-draft-actions').hidden = !dirty;
  disable('#data-save, #data-discard, #data-row-new, .data-cell, .data-cell-input', node => frozen || node.dataset.readonly === 'true');
  disable('#data-row-query, #data-more, #data-edit-table', () => dirty);
  disable('[data-sort]', node => dirty || table.columns.find(column => column.id === node.dataset.sort).type === 'json');
  disable('#data-row-delete', () => frozen || !panel.querySelector('[data-row-select]:checked'));
  panel.querySelector('#data-save').textContent = draft?.saving ? 'Saving...' : 'Save';
}
function dataRenderRows() {
  const panel = document.querySelector('#data-detail'), table = _data.table, draft = dataDraft();
  const rows = [..._data.rows, ...(draft?.added.values() || [])].filter(row => !draft?.deleted.has(row.id));
  const body = panel.querySelector('tbody');
  body.innerHTML = rows.map(row => `<tr data-row="${row.id}"><td class="data-check"><input type="checkbox" data-row-select="${row.id}" aria-label="Select row ${row.position + 1}" ${table.append_only && !draft?.added.has(row.id) ? 'disabled' : ''}></td>`
    + `${table.columns.map(column => `<td data-column="${column.id}"></td>`).join('')}</tr>`).join('');
  let empty = panel.querySelector('#data-empty-rows');
  if (!empty) {
    empty = document.createElement('p');
    Object.assign(empty, {id: 'data-empty-rows', className: 'data-empty muted', textContent: 'No rows'});
    body.closest('table').after(empty);
  }
  empty.hidden = rows.length > 0;
  for (const row of rows) for (const column of table.columns) dataRenderCell(body.querySelector(`[data-row="${row.id}"] [data-column="${column.id}"]`), row, column);
  panel.querySelector('#data-row-count').textContent = `${rows.length} of ${table.row_count + (draft?.added.size || 0) - (draft?.deleted.size || 0)} rows`;
  body.querySelectorAll('[data-row-select]').forEach(node => { node.onchange = dataSyncDraft; });
  const all = panel.querySelector('#data-select-all');
  all.checked = false;
  all.disabled = table.append_only && !draft?.added.size;
  all.onchange = () => {
    body.querySelectorAll('[data-row-select]:not(:disabled)').forEach(node => { node.checked = all.checked; });
    dataSyncDraft();
  };
  dataSyncDraft();
}
function dataRenderCell(cell, row, column, editing = false) {
  if (editing) ++_dataDetail;
  const edits = dataDraft()?.edits.get(row.id), changed = edits?.has(column.id), stored = dataCell(row, column.id);
  const value = changed ? edits.get(column.id) : stored;
  const rerender = () => dataRenderCell(cell, row, column);
  const put = (draft, same, next) => {
    const values = draft.edits.get(row.id) || new Map();
    if (same) values.delete(column.id); else values.set(column.id, next);
    if (values.size) draft.edits.set(row.id, values); else draft.edits.delete(row.id);
    return values;
  };
  const refocus = () => { rerender(); dataSyncDraft(); cell.querySelector('button').focus(); };
  cell.classList.toggle('data-modified', !!changed);
  if (column.type !== 'boolean' && (editing || changed)) {
    const input = document.createElement(column.type === 'text' || column.type === 'json' ? 'textarea' : 'input');
    input.className = 'data-cell-input';
    input.dataset.cellInput = column.id;
    input.setAttribute('aria-label', column.name);
    if (input.tagName === 'INPUT') { input.type = column.type; if (column.type === 'number') input.step = 'any'; }
    const original = column.type === 'json' && stored != null ? JSON.stringify(stored) : dataValue(stored);
    input.value = changed ? dataValue(value) : original;
    input.oninput = () => {
      const bad = input.validity.badInput;
      const values = put(dataStartDraft(), input.value === original && !bad, bad ? `Invalid ${column.type}` : input.value);
      input.setCustomValidity('');
      try { dataParseCell(input.value, column, input); } catch (error) { input.setCustomValidity(error.message); }
      cell.classList.toggle('data-modified', values.has(column.id));
      dataSyncDraft();
    };
    input.onblur = () => { if (!dataDraft()?.edits.get(row.id)?.has(column.id)) rerender(); };
    input.onkeydown = event => {
      if (event.key === 'Escape') {
        const draft = dataDraft();
        if (draft?.edits.has(row.id)) put(draft, true);
        refocus();
      } else if (event.key === 'Enter' && input.tagName === 'INPUT') input.blur();
    };
    cell.replaceChildren(input);
    if (editing) input.focus();
    return;
  }
  const button = document.createElement('button'), table = _data.table, added = dataDraft()?.added.has(row.id);
  button.type = 'button';
  button.className = 'data-cell';
  button.dataset.readonly = String(!!(table.append_only && !added) || (table.readonly_columns || []).includes(column.id)
    || (!added && (table.identity_columns || []).includes(column.id)));
  button.disabled = table.archived || !!dataDraft()?.saving || button.dataset.readonly === 'true';
  button.title = `${column.name}: ${dataValue(value).slice(0, 1000)}`;
  if (column.type === 'boolean') {
    for (const [name, text] of [['role', 'checkbox'], ['aria-checked', value == null ? 'mixed' : String(value)], ['aria-label', column.name]]) button.setAttribute(name, text);
    const box = document.createElement('input');
    Object.assign(box, {type: 'checkbox', tabIndex: -1, checked: value === true, indeterminate: value == null});
    box.setAttribute('aria-hidden', 'true');
    button.appendChild(box);
    button.onclick = () => {
      const next = value !== true;
      put(dataStartDraft(), next === stored, next);
      refocus();
    };
  } else {
    button.textContent = dataValue(value).slice(0, 300) || '-';
    button.onclick = () => dataRenderCell(cell, row, column, true);
  }
  cell.replaceChildren(button);
}
// Throws a message for the user; empty is null. `input`, when given, contributes its own validity.
function dataParseCell(value, column, input) {
  const refuse = what => { throw new Error(`Enter ${what} for ${column.name}.`); };
  if (input && !input.validity.valid) refuse(`a valid ${column.type}`);
  if (value === '' || value == null) return null;
  if (column.type === 'number') return Number.isFinite(Number(value)) ? Number(value) : refuse('a valid number');
  if (column.type === 'json') { try { return JSON.parse(value); } catch (_) { refuse('valid JSON'); } }
  if (column.type === 'date' && (!/^\d{4}-\d{2}-\d{2}$/.test(value) || !Number.isFinite(Date.parse(value)) || new Date(value).toISOString().slice(0, 10) !== value))
    refuse('a valid date');
  return value;
}
async function dataSaveRows() {
  const project = dataTarget(), id = _data.selected, key = dataDraftKey(), draft = dataDraft(), panel = document.querySelector('#data-detail');
  const visible = () => dataActive(project, document.querySelector('#data-detail')) && _data.mode === 'tables' && _data.selected === id;
  if (!draft || draft.saving) return;
  try {
    document.querySelector('#data-error').hidden = true;
    for (const input of panel.querySelectorAll('.data-cell-input')) if (!input.reportValidity()) return;
    const rows = [...new Set([...draft.added.keys(), ...draft.edits.keys()])].map(rowId => ({...(draft.added.has(rowId) ? {} : {id: rowId}),
      cells: Object.fromEntries([...(draft.edits.get(rowId) || [])].map(([columnId, value]) => [columnId, dataParseCell(value, draft.table.columns.find(column => column.id === columnId))]))}));
    const args = {table_id: id, expected_revision: draft.table.revision, rows, delete_ids: [...draft.deleted]};
    const binding = JSON.stringify(args);
    if (draft.attempt?.binding !== binding) draft.attempt = {binding, key: newRequestId()};
    draft.saving = true;
    dataSyncDraft();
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
  let attempt;   // one idempotency key for as long as the same request is retried
  const submit = (op, args) => {
    const binding = JSON.stringify([op, args]);
    if (attempt?.binding !== binding) attempt = {binding, key: newRequestId()};
    return dataCall(project, op, {...args, idempotency_key: attempt.key});
  };
  return modal({title: esc(title), body: `<div class="data-form">${body}<p class="data-form-error" role="alert"></p></div>`, width: 680,
    actions: [{label: 'Save', primary: true, onClick: async (close, el) => {
      const button = el.querySelector('.mfoot .primary');
      button.disabled = true;
      try {
        const result = await save(el, submit);
        close();
        if (dataInScope(project)) await after?.(result);
      } catch (error) { el.querySelector('.data-form-error').textContent = error.message; }
      finally { if (button.isConnected) button.disabled = false; }
    }}]});
}

function dataTableEditor(table = null) {
  const project = dataTarget();   // kept for saving, whatever the page shows afterwards
  const fixed = table ? table.table_kind || 'general' : null, startCrm = fixed === 'crm';
  const plainColumn = {id: 'name', name: 'Name', type: 'text'};
  const addButton = (id, label) => `<button type="button" class="btn-line btn-sm" id="${id}">${SVG_TPLUS}${label}</button>`;
  const body = `<label>Title<input class="inp" id="data-title" maxlength="200" value="${esc(table?.title || '')}"></label>`
    + (table ? `<p class="muted" id="data-kind-fixed">${startCrm ? 'CRM table: its entries are existing records. The kind cannot be changed.' : 'General table'}</p>`
      : '<label>Kind<select class="inp" id="data-kind"><option value="general">General table</option><option value="crm">CRM (entries are existing records)</option></select></label>')
    + `<label>Description<textarea class="inp" id="data-description">${esc(table?.description || '')}</textarea></label>`
    + `<fieldset id="data-stages-box" ${startCrm ? '' : 'hidden'}><legend>Stages <span class="muted">(optional; independent of Task state)</span></legend><div id="data-stages"></div>${addButton('data-stage-add', 'Add stage')}</fieldset>`
    + `<fieldset><legend>Columns</legend><div id="data-columns"></div>${addButton('data-column-add', 'Add column')}</fieldset>`
    + `<label>Topics<input class="inp" data-tags="topics" value="${esc((table?.tags.topics || []).join(', '))}"></label>`
    + (table ? `<label class="data-binary"><input type="checkbox" id="data-table-archived" ${table.archived ? 'checked' : ''}>Archived</label>` : '');
  const editor = dataForm(table ? 'Edit table' : 'New table', body, async (el, submit) => {
    const crm = isCrm();
    const field = (row, name) => row.querySelector(`[data-field=${name}]`);
    const stages = [...el.querySelectorAll('.data-stage')].map(row => ({id: field(row, 'id').value.trim(), name: field(row, 'name').value.trim(),
      ...(field(row, 'archived').checked ? {archived: true} : {})}));
    const columns = [...el.querySelectorAll('.data-column')].map(row => {
      const source = field(row, 'source').value;
      return {id: field(row, 'id').value, name: field(row, 'name').value, type: row.querySelector('select[aria-label="Column type"]').value,
        ...(crm && source ? {record_field: source === 'fields.' ? 'fields.' + field(row, 'custom').value.trim() : source} : {})};
    });
    const tags = Object.fromEntries([...el.querySelectorAll('[data-tags]')].map(node => [node.dataset.tags, [...new Set(node.value.split(',').map(v => v.trim()).filter(Boolean))]]));
    const changes = {title: el.querySelector('#data-title').value.trim(), description: el.querySelector('#data-description').value, columns, tags,
      ...(crm ? {crm_config: {stages}} : {}), ...(table ? {archived: el.querySelector('#data-table-archived').checked} : {})};
    return submit(table ? 'tables_update' : 'tables_create',
      table ? {table_id: table.id, expected_revision: table.revision, changes} : {...changes, ...(crm ? {table_kind: 'crm'} : {})});
  }, async result => { if (dataView()) { _data.selected = result.table.id; _data.mode = 'tables'; await renderTables(dataContainer()); } }, project);
  const root = editor.el, host = root.querySelector('#data-columns'), stageHost = root.querySelector('#data-stages'), kind = root.querySelector('#data-kind');
  const isCrm = () => fixed ? startCrm : kind.value === 'crm';
  const known = value => CRM_RECORD_FIELDS.find(([field]) => field === value);
  const option = (value, label, selected) => `<option value="${value}" ${selected ? 'selected' : ''}>${label}</option>`;
  const removeButton = what => `<button type="button" class="data-icon" title="Remove ${what}" aria-label="Remove ${what}">${SVG_X}</button>`;
  const append = (parent, className, html) => {
    const row = document.createElement('div');
    row.className = className;
    row.innerHTML = html;
    row.querySelector('button').onclick = () => row.remove();
    parent.appendChild(row);
    return row;
  };
  const addColumn = (column, existing = false) => {
    const custom = column.record_field?.startsWith('fields.') ? column.record_field.slice(7) : '';
    const row = append(host, 'data-column', `<input class="inp" data-field="id" aria-label="Column ID" value="${esc(column.id)}" ${existing ? 'readonly' : ''}><input class="inp" data-field="name" aria-label="Column name" value="${esc(column.name)}">`
      + `<select class="inp" aria-label="Column type">${['text', 'number', 'boolean', 'date', 'json'].map(type => `<option ${type === column.type ? 'selected' : ''}>${type}</option>`).join('')}</select>`
      + `<span class="data-column-crm" ${isCrm() ? '' : 'hidden'}><select class="inp" data-field="source" aria-label="Column source"><option value="">Local to this table</option>`
      + CRM_RECORD_FIELDS.map(([field, label]) => option(field, `Record: ${esc(label)}`, field === column.record_field)).join('')
      + option('fields.', 'Record: custom field…', column.record_field?.startsWith('fields.'))
      + `</select><input class="inp" data-field="custom" aria-label="Custom field id" placeholder="custom field id" value="${esc(custom)}" ${custom || column.record_field === 'fields.' ? '' : 'hidden'}></span>${removeButton('column')}`);
    const source = row.querySelector('[data-field=source]'), type = row.querySelector('select[aria-label="Column type"]');
    source.onchange = () => {
      const field = known(source.value);
      row.querySelector('[data-field=custom]').hidden = source.value !== 'fields.';
      if (field) type.value = field[2];
      type.disabled = !!field;
    };
    if (known(column.record_field)) type.disabled = true;
  };
  const addStage = (stage, existing = false) => {
    const row = append(stageHost, 'data-stage', `<input class="inp" data-field="name" aria-label="Stage name" maxlength="200" value="${esc(stage.name)}"><input class="inp" data-field="id" aria-label="Stage ID" value="${esc(stage.id)}" ${existing ? 'readonly' : ''}>`
      + `<label class="data-binary"><input type="checkbox" data-field="archived" ${stage.archived ? 'checked' : ''}>Retired</label>${removeButton('stage')}`);
    const name = row.querySelector('[data-field=name]'), id = row.querySelector('[data-field=id]');
    if (!existing) name.oninput = () => {
      if (!id.dataset.touched) id.value = name.value.trim().toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '').replace(/^(\d)/, 's_$1').slice(0, 60);
    };
    id.oninput = () => { id.dataset.touched = '1'; };
    return name;
  };
  const paintKind = () => {
    const crm = isCrm();
    root.querySelector('#data-stages-box').hidden = !crm;
    host.querySelectorAll('.data-column-crm').forEach(node => { node.hidden = !crm; });
    host.classList.toggle('data-columns-crm', crm);
  };
  for (const column of table?.columns || [plainColumn]) addColumn(column, !!table);
  for (const stage of table?.crm_config?.stages || []) addStage(stage, true);
  if (kind) kind.onchange = () => {
    const first = name => host.querySelector(`[data-field=${name}]`)?.value;
    const untouched = host.children.length === 1 && first('id') === 'name' && first('name') === 'Name';
    const defaults = host.children.length === CRM_DEFAULT_COLUMNS.length && first('id') === 'record_name';
    const next = kind.value === 'crm' && untouched ? CRM_DEFAULT_COLUMNS : kind.value === 'general' && defaults ? [plainColumn] : null;
    if (next) { host.replaceChildren(); next.forEach(column => addColumn(column)); }
    paintKind();
  };
  paintKind();
  root.querySelector('#data-stage-add').onclick = () => addStage({id: '', name: ''}).focus();
  root.querySelector('#data-column-add').onclick = () => {
    const ids = [...host.querySelectorAll('[data-field=id]')].map(node => node.value);
    let n = 1;
    while (ids.includes('column_' + n)) n++;
    addColumn({id: 'column_' + n, name: 'Column ' + n, type: 'text'});
    paintKind();
  };
}

async function dataOpenUpload(id) {
  const project = state.project, panel = document.querySelector('#data-detail'), generation = ++_dataDetail;
  if (!panel) return;
  if (_data.selected !== id) panel.innerHTML = '<p class="data-empty muted">Loading...</p>';
  dataSelect(id);
  const stale = () => !dataActive(project, panel) || generation !== _dataDetail;
  try {
    const {upload} = await dataCall(project, 'data_uploads_get', {upload_id: id});
    if (stale()) return;
    panel.innerHTML = `<header class="data-heading">${dataIconButton('data-back', 'Back to uploads', aicon('arrow-left', 'currentColor', 18))}<h1>${esc(upload.metadata.filename)}</h1></header>`
      + `<p class="data-description">${esc(fmtBytes(upload.metadata.size))} · ${esc(sjDateTime(upload.created_at))}</p><p class="data-description">${esc(upload.metadata.notes || '')}</p>`
      + `<a class="data-download" href="${dataDownload(project, id)}" download>Download original</a><div id="data-upload-work"></div>`
      + `<div class="data-linked-tables">${upload.tables.map(table => `<button type="button" class="btn-line btn-sm" data-linked-table="${table.id}">${esc(table.title)}</button>`).join('')}</div>`;
    panel.querySelector('#data-back').onclick = dataBack;
    workRelatedChips(panel.querySelector('#data-upload-work'), project, 'uploads', id);
    panel.querySelectorAll('[data-linked-table]').forEach(button => button.onclick = () => tablesOpen(project, button.dataset.linkedTable));
  } catch (error) { if (!stale()) dataError(error); }
}

async function tablesOpen(project, id, mode = 'tables') {
  const embedded = embeddedAgentPane && embeddedTablesView();
  if (!embedded && !(project != null && state.scope === 'project' && state.project === project)) {
    if (project != null && !state.projects.some(entry => entry.slug === project)) { say('This project is unavailable.', {error: true}); return; }
    const link = {scope: project == null ? 'global' : project, id: id || '', mode};
    if (embeddedAgentPane) return window.parent.agentWorkspaceEscape?.({table: link});
    if (!id) return agentOpenRecordReference(RW_TABLES_REF);
    const row = project == null ? null : state.projects.find(entry => entry.slug === project), uploads = mode === 'uploads';
    return agentOpenRecordReference({type: uploads ? 'reference' : 'table', id, project_id: row ? row.id || row.project_id : null,
      project_slug: project, resource_type: uploads ? 'documents' : 'data_tables'});
  }
  if (project == null) {
    if (!dataGlobal()) await selectGlobal('tables');
    else if (state.globalTab !== 'tables') await goGlobalTab('tables');
    if (!dataGlobal() || state.globalTab !== 'tables') return;
    _data.mode = 'tables';
  } else {
    if (state.project !== project) return;
    await goTab('tables');
    if (state.project !== project || state.tab !== 'context' || state.ctx !== '_tables') return;
    _data.mode = mode;
  }
  _data.selected = id;
  await renderTables(dataContainer());
}

function tablesListMount(host, {navigate}) {
  let disposed = false, generation = 0, timer = null, query = '', groups = null;
  host.classList.add('record-panel', 'tables-list');
  const tools = elt('div', 'rw-table-tools'), body = elt('div');
  tools.innerHTML = searchField({placeholder: 'Find a table'});
  host.replaceChildren(tools, body);
  const search = tools.querySelector('input');
  const read = (project, cursor = null) => dataCall(project ? project.slug : null, 'tables_list',
    {limit: 50, ...(query ? {query} : {}), ...(cursor ? {cursor} : {})});
  function row(table, project) {
    const line = elt('div', 'rw-project-row'), open = elt('button', 'rw-project-open'), icon = elt('span', 'rw-project-icon');
    open.type = 'button';
    icon.innerHTML = RW_TABLE_ICON;
    const crm = crmIsCrm(table), rows = table.row_count;
    open.append(icon, elt('span', 'rw-project-label', table.title || 'Untitled'),
      elt('span', 'rw-project-state', `${crm ? 'CRM, ' : ''}${rows} ${crm ? 'record' : 'row'}${rows === 1 ? '' : 's'}`));
    if (table.description) open.title = table.description;
    open.onclick = () => { void navigate(rwRecordFromItem({source: {type: 'table', id: table.id, label: table.title, resource_type: 'data_tables',
      project_id: project ? project.id || project.project_id : null, project_slug: project?.slug, project_name: project?.name}})); };
    line.append(open);
    return line;
  }
  function section(group) {
    const {project, items, cursor, failed} = group, box = elt('section'), name = project ? workspaceProjectLabel(project) : 'Global';
    box.append(elt('h4', '', name), ...items.map(table => row(table, project)));
    if (failed) box.append(stateBlock('failed', `The tables of ${name} could not be loaded.`, {run: () => { void more(group); }}));
    else if (cursor) {
      const button = elt('button', 'btn-line btn-sm rw-project-more', 'Load more');
      button.type = 'button';
      button.onclick = () => { button.disabled = true; void more(group); };
      box.append(button);
    }
    return box;
  }
  function paint() {
    if (!groups) return body.replaceChildren(stateBlock('loading'));
    const shown = groups.filter(group => group.items.length || group.failed);
    body.replaceChildren(...(shown.length ? shown.map(section)
      : [stateBlock('empty', query ? `No table has “${query}” in its name or description.` : 'No tables yet. Ask Ordubashy to make one.')]));
  }
  async function fill(group, own) {
    try {
      const page = await read(group.project, group.cursor);
      if (disposed || own !== generation) return;
      group.items = [...group.items, ...(page.items || [])];
      group.cursor = page.next_cursor || null;
      group.failed = false;
    } catch (_) { if (!disposed && own === generation) group.failed = true; }
  }
  async function more(group) {
    const own = generation;
    await fill(group, own);
    if (!disposed && own === generation) paint();
  }
  async function load() {
    const own = ++generation, found = [null, ...workspaceProjects()].map(project => ({project, items: [], cursor: null, failed: false})), queue = [...found];
    paint();
    await Promise.all(Array.from({length: Math.min(4, queue.length)}, async () => {
      while (queue.length && !disposed && own === generation) await fill(queue.shift(), own);
    }));
    if (disposed || own !== generation) return;
    groups = found;
    paint();
  }
  search.oninput = () => {
    clearTimeout(timer);
    timer = setTimeout(() => { if (search.value.trim() !== query) { query = search.value.trim(); void load(); } }, 300);
  };
  void load();
  return {dirty: () => false, hasUnsaved: () => false, onShow: load, dispose() { disposed = true; generation++; clearTimeout(timer); host.replaceChildren(); }};
}
