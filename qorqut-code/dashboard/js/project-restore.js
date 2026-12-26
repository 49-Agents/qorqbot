// Settings > Projects: the owner's archived projects, each with Restore. Restore returns the project and its resources; no agent
// is restored or started. The list, an empty list and a failed read are all said in the host.
const projectRestoreKeys = new Map();   // project id -> idempotency key kept until success

function projectRestoreRows(data) {
  const items = Array.isArray(data?.items) ? data.items : Array.isArray(data) ? data : null;
  if (!items) throw new Error('Archived projects are unavailable.');
  return items.map(item => ({...item, id: item.project_id || item.id})).filter(item => item.id);
}

// `painted` is called whenever the host has new rows, so the Settings search can filter them.
async function projectRestoreMount(host, {painted = () => {}} = {}) {
  if (!host) return;
  if (state.session?.is_owner === false) { host.replaceChildren(stateBlock('empty', 'Only the owner can restore projects.')); return; }
  if (!host.childElementCount) host.replaceChildren(stateBlock('loading'));
  let rows;
  try { rows = projectRestoreRows(coreData(await api('/root/projects/archived'))); }
  catch (error) {
    if (host.isConnected) host.replaceChildren(stateBlock('failed', uiFailure(error, {load: true}), {run: () => projectRestoreMount(host, {painted})}));
    return;
  }
  if (!host.isConnected) return;
  if (!rows.length) { host.replaceChildren(stateBlock('empty', 'No archived projects.')); return; }
  host.innerHTML = rows.map(row => settingsRow({label: esc(row.name || row.slug), keywords: 'archived project restore bring back ' + (row.slug || ''),
    help: row.archived_at ? `Archived ${esc(sjDateTime(row.archived_at, {dateStyle: 'medium'}))}` : '',
    control: `<button type="button" class="btn-line btn-sm" data-restore-project="${esc(row.id)}" aria-label="Restore ${esc(row.name || row.slug)}">Restore</button>`})).join('');
  host.querySelectorAll('[data-restore-project]').forEach(button => {
    button.onclick = () => projectRestoreConfirm(rows.find(row => row.id === button.dataset.restoreProject), host, painted);
  });
  painted();
}

function projectRestoreConfirm(row, host, painted) {
  if (!row) return;
  const name = row.name || row.slug;
  let busy = false;
  modal({
    title: `Restore ${name}?`, width: 460,
    body: `<p>${esc(name)} returns to the project menu with its resources.</p>
      <p class="muted">Its saved work is preserved. No agent is restored and no session starts.</p>
      <p class="ferr" id="project-restore-error" role="alert" hidden></p>`,
    actions: [
      { label: 'Cancel', onClick: close => close() },
      { label: 'Restore', primary: true, onClick: async (close, el) => {
        if (busy) return;
        busy = true;
        const error = el.querySelector('#project-restore-error'), button = el.querySelector('.mfoot .primary');
        if (button) button.disabled = true;
        error.hidden = true;
        if (!projectRestoreKeys.has(row.id)) projectRestoreKeys.set(row.id, newRequestId());
        try {
          const data = coreData(await post('/root/project-restore', {project_id: row.id, expected_revision: row.revision,
            idempotency_key: projectRestoreKeys.get(row.id)}));
          projectRestoreKeys.delete(row.id);
          close();
          say(`${name} is back in the project menu.`, {at: host});
          await loadProject({preserveNavigation: true});
          if (host.isConnected) void projectRestoreMount(host, {painted});
        } catch (failure) {
          // A changed project needs a fresh read and a new attempt.
          if (failure.code === 'revision_conflict' || failure.code === 'project_not_archived') projectRestoreKeys.delete(row.id);
          error.hidden = false;
          error.textContent = uiFailure(failure);
        } finally {
          busy = false;
          if (button) button.disabled = false;
        }
      } },
    ],
  });
}
