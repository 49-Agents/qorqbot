const projectRestoreKeys = new Map();   // by project id; a retry resends the key until one succeeds

function projectRestoreRows(data) {
  let items = data?.items;
  if (!Array.isArray(items)) items = data;
  if (!Array.isArray(items)) throw new Error('Archived projects are unavailable.');
  return items.flatMap(item => {
    const id = item.project_id || item.id;
    return id ? [{...item, id}] : [];
  });
}

// `painted` runs whenever the host has new rows, so the Settings search can filter them.
async function projectRestoreMount(host, {painted = () => {}} = {}) {
  if (!host) return;
  const show = (...args) => host.replaceChildren(stateBlock(...args));
  if (state.session?.is_owner === false) return void show('empty', 'Only the owner can restore projects.');
  if (!host.childElementCount) show('loading');
  let rows;
  try { rows = projectRestoreRows(coreData(await api('/root/projects/archived'))); }
  catch (error) {
    if (host.isConnected) show('failed', uiFailure(error, {load: true}), {run: () => projectRestoreMount(host, {painted})});
    return;
  }
  if (!host.isConnected) return;
  if (!rows.length) return void show('empty', 'No archived projects.');
  host.innerHTML = rows.map(({id, name, slug, archived_at: at}) => settingsRow({
    label: esc(name || slug), keywords: 'archived project restore bring back ' + (slug || ''),
    help: at ? `Archived ${esc(sjDateTime(at, {dateStyle: 'medium'}))}` : '',
    control: `<button type="button" class="btn-line btn-sm" data-restore-project="${esc(id)}" aria-label="Restore ${esc(name || slug)}">Restore</button>`,
  })).join('');
  for (const button of host.querySelectorAll('[data-restore-project]'))
    button.onclick = () => projectRestoreConfirm(rows.find(row => row.id === button.dataset.restoreProject), host, painted);
  painted();
}

function projectRestoreConfirm(row, host, painted) {
  if (!row) return;
  const name = row.name || row.slug;
  let busy = false;
  const restore = {label: 'Restore', primary: true, async onClick(close, el) {
    if (busy) return;
    busy = true;
    const problem = el.querySelector('#project-restore-error'), button = el.querySelector('.mfoot .primary');
    if (button) button.disabled = true;
    problem.hidden = true;
    let key = projectRestoreKeys.get(row.id);
    if (key === undefined) projectRestoreKeys.set(row.id, key = newRequestId());
    try {
      coreData(await post('/root/project-restore', {project_id: row.id, expected_revision: row.revision, idempotency_key: key}));
      projectRestoreKeys.delete(row.id);
      close();
      say(`${name} is back in the project menu.`, {at: host});
      await loadProject({preserveNavigation: true});
      if (host.isConnected) void projectRestoreMount(host, {painted});
    } catch (failure) {
      // These need a fresh read, so the next attempt is a new request.
      if (['revision_conflict', 'project_not_archived'].includes(failure.code)) projectRestoreKeys.delete(row.id);
      problem.hidden = false;
      problem.textContent = uiFailure(failure);
    } finally {
      busy = false;
      if (button) button.disabled = false;
    }
  }};
  modal({
    title: `Restore ${name}?`, width: 460,
    body: `<p>${esc(name)} returns to the project menu with its resources.</p>
      <p class="muted">Its saved work is preserved. No agent is restored and no session starts.</p>
      <p class="ferr" id="project-restore-error" role="alert" hidden></p>`,
    actions: [{label: 'Cancel', onClick: close => close()}, restore],
  });
}
