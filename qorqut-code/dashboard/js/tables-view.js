// The whole of tables-view.html (no app shell; needs js/safe-links.js).
(() => {
  const $ = id => document.getElementById(id);
  const status = $('tv-status'), wrap = $('tv-wrap'), foot = $('tv-foot'), more = $('tv-more'), count = $('tv-count');
  const fail = text => { status.textContent = text; status.hidden = false; wrap.hidden = true; foot.hidden = true; };
  const route = tableViewRoute(location.search);
  if (!route) return fail('This table link is not valid.');
  const {tableId, projectId = null} = route;
  const UNREACHABLE = 'The table could not be reached.', MISSING = 'This table was not found.', UNLOADED = 'The table could not be loaded.';
  const request = (url, options) => fetch(url, options).catch(() => { throw new Error(UNREACHABLE); });
  const call = async (path, body) => {
    const response = await request('/api' + path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    let payload = null;
    try { payload = await response.json(); } catch (_) {}
    if (response.status === 404) throw new Error(MISSING);
    if (response.status === 403) throw new Error('Only the owner can open this table.');
    if (!response.ok || payload?.status !== 'ok' || !payload.data) throw new Error(UNLOADED);
    return payload.data;
  };
  // With no project id the root route finds the table's project itself.
  const operations = async () => {
    if (projectId === null) return '/root/operations/';
    const response = await request('/api/project');
    const list = response.ok ? await response.json() : null;
    const slug = Array.isArray(list) ? list.find(entry => entry?.id === projectId)?.slug : null;
    if (typeof slug !== 'string' || !slug) throw new Error(MISSING);
    return `/project/${encodeURIComponent(slug)}/operations/`;
  };
  const text = value => value == null ? '' : typeof value === 'object' ? JSON.stringify(value) : String(value);
  const add = (parent, tag, content = '') => {
    const node = parent.appendChild(document.createElement(tag));
    node.textContent = content;
    return node;
  };

  (async () => {
    try {
      const path = await operations();
      const {table} = await call(path + 'tables_get', {table_id: tableId});
      if (!Array.isArray(table?.columns)) throw new Error(UNLOADED);
      const {columns} = table, crm = table.table_kind === 'crm';
      document.title = table.title;
      $('tv-title').textContent = table.title;
      $('tv-note').textContent = table.archived ? 'Archived, read only' : 'Read only';
      $('tv-open').href = `/?table_id=${encodeURIComponent(table.id)}${table.project_id ? `&project_id=${encodeURIComponent(table.project_id)}` : ''}#/global/agents`;
      $('tv-open').hidden = false;
      const stages = new Map((table.crm_config?.stages || []).map(stage => [stage.id, stage.name]));
      wrap.querySelector('thead').innerHTML = '';
      const head = document.createElement('tr'), names = columns.map(column => column.name);
      for (const label of crm ? ['Record', ...names, 'Stage', 'Task state'] : names) add(head, 'th', label).scope = 'col';
      wrap.querySelector('thead').appendChild(head);
      const body = wrap.querySelector('tbody');
      const cells = (tr, row) => {
        for (const column of columns) add(tr, 'td', text(row.cells && Object.hasOwn(row.cells, column.id) ? row.cells[column.id] : null));
      };
      const crmRow = (tr, row) => {
        if (row.unavailable || !row.record || !row.record_ref) {
          add(tr, 'td', 'Unavailable record');
          for (let i = 0; i < columns.length + 2; i++) add(tr, 'td');
          return;
        }
        const ref = row.record_ref, refProject = ref.project_id ?? null;
        const scoped = refProject === null || /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(String(refProject));
        const href = typeof ref.id === 'string' && scoped ? safeLinkUrl(openTaskHref(ref.id, refProject)) : null;
        const name = text(row.record.title || row.record.name || ref.id);
        if (href) add(add(tr, 'td'), 'a', name).href = href; else add(tr, 'td', name);
        cells(tr, row);
        add(tr, 'td', stages.get(row.stage_id) || '');
        add(tr, 'td', text(row.record.status));
      };
      let cursor = null, total = 0, loading = false;
      const load = async () => {
        if (loading) return;
        loading = more.disabled = true;
        try {
          const page = await call(path + (crm ? 'crm_entries_list' : 'tables_rows_list'), {table_id: table.id, limit: 50, ...(cursor ? {cursor} : {})});
          for (const row of page.items) {
            const tr = document.createElement('tr');
            (crm ? crmRow : cells)(tr, row);
            body.appendChild(tr);
          }
          total += page.items.length;
          cursor = page.next_cursor || null;
          status.hidden = total > 0;
          status.textContent = total ? '' : 'This table has no rows.';
          wrap.hidden = !total;
          foot.hidden = !total;
          const shown = total === 1 ? '1 row' : `${total} rows`;
          count.textContent = cursor ? `${shown} shown, more available` : shown;
          more.hidden = !cursor;
        } catch (error) {
          if (total) count.textContent = error.message; else fail(error.message);
        } finally { loading = more.disabled = false; }
      };
      more.onclick = load;
      await load();
    } catch (error) { fail(error.message); }
  })();
})();
