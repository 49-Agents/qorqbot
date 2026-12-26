const AGFILES_ICONS = {
  folder: 'M3 7V5a2 2 0 0 1 2-2h5l2 3h7a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Z',
  file: 'M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8Zm0 0v6h6M8 13h8M8 17h5',
  code: 'm8 6-6 6 6 6m8-12 6 6-6 6m-3-15-2 18',
  tasks: 'm3 6 1 1 2-2m-3 8 1 1 2-2m-3 8 1 1 2-2M10 6h11M10 13h11M10 20h11',
  signoffs: 'M8 15v-3c0-2 1-2 1-5a3 3 0 1 1 6 0c0 3 1 3 1 5v3M5 15h14l2 4H3ZM5 22h14',
  subprojects: 'M3 3h6v6H3ZM15 15h6v6h-6ZM15 3h6v6h-6ZM6 9v9h9M9 6h6',
  chevron: 'm9 5 7 7-7 7',
  refresh: 'M20 7a9 9 0 1 0 1 8M20 2v6h-6',
  search: 'M21 21l-5-5M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0',
  external: 'M14 3h7v7m0-7L10 14M10 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-5',
  copy: 'M9 9h12v12H9ZM5 15H3V3h12v2',
  board: 'M3 5h4v16H3ZM10 5h4v9h-4ZM17 5h4v12h-4Z',
};
function agentFilesIcon(name) {
  return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${AGFILES_ICONS[name] || AGFILES_ICONS.file}"/></svg>`;
}
const AGFILES_QUIET_MS = 5000;
// Runs `run` soon after a call but at most once per `ms`; calls in between share the next run.
function agentFilesPaced(run, ms = AGFILES_QUIET_MS) {
  let last = -Infinity, timer = null;
  const call = () => { timer ??= setTimeout(() => { timer = null; last = Date.now(); run(); }, Math.max(0, last + ms - Date.now())); };
  call.stop = () => { clearTimeout(timer); timer = null; };
  return call;
}
T_VIEW_LABEL.files = 'Files';
T_VIEW_ICON.files = agentFilesIcon('folder');

function agentFilesMetrics(project) {
  const counts = [['tasks', project?.open_tasks, 'Open tasks, including snoozed tasks; all assignees'],
    ['signoffs', project?.signoffs, 'Pending signoffs visible to you'], ['subprojects', project?.subprojects, 'Active subprojects']];
  return `<span class="agfiles-metrics">${counts.map(([icon, value, text]) => {
    const title = esc(project ? text : 'Unavailable for this folder: no active accessible project record');
    return `<span title="${title}" aria-label="${title}: ${value == null ? 'unavailable' : value}">${agentFilesIcon(icon)}<span>${value ?? '—'}</span></span>`;
  }).join('')}</span>`;
}
function agentFilesEntryIcon(entry) {
  return agentFilesIcon(entry.kind === 'directory' ? entry.name === 'code' ? 'code' : 'folder' : 'file');
}
const AGFILES_TOP_LEVEL = new Set(['projects', 'notes']), AGFILES_SYSTEM_ANYWHERE = new Set(['CLAUDE.md', 'AGENTS.md']),
  AGFILES_SYSTEM_IN_PROJECT = new Set(['agents', 'browser', 'context', 'tables']);
const AGFILES_PROJECT_FOLDER = /^projects\/[^/]+(?:\/subprojects\/[^/]+)*$/;
// Must match system_entry in qorqut/file_viewer/explorer.py, which the server's search applies.
function agentFilesIsSystem(entry) {
  const parent = entry.path.slice(0, Math.max(0, entry.path.lastIndexOf('/')));
  if (entry.name.startsWith('.')) return true;
  if (!parent) return !(AGFILES_TOP_LEVEL.has(entry.name) && entry.kind === 'directory');
  return AGFILES_SYSTEM_ANYWHERE.has(entry.name) || AGFILES_PROJECT_FOLDER.test(parent) && AGFILES_SYSTEM_IN_PROJECT.has(entry.name);
}
function agentFilesInSystem(path) {
  const parts = path.split('/').filter(Boolean);
  return parts.some((name, i) => agentFilesIsSystem({name, path: parts.slice(0, i + 1).join('/'), kind: 'directory'}));
}
function agentFilesSize(bytes) {
  return bytes < 1024 ? `${bytes} B` : bytes < 1024 * 1024 ? `${(bytes / 1024).toFixed(1)} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

const AGFILES_SEARCH_LETTERS = 2, AGFILES_SEARCH_WAIT_MS = 250;
function agentFilesMount(p) {
  if (!agentPaneViewAllowed(p.workspaceRole, 'files')) return;
  const host = $('#agpad-body', p.el);
  if (!host) return;
  host.classList.add('agfiles-host');
  const saved = p.filesState || {};
  const s = {dirs: new Map(), expanded: new Set(saved.expanded || ['', 'projects']), selected: saved.selected || {path: 'projects', name: 'Projects', kind: 'directory'},
    system: !!saved.system, filter: saved.search || '', found: null, searchRun: 0, searchTimer: null, searchControl: null, closed: false, generation: 0, controllers: new Set()};
  const icon = agentFilesIcon;
  const shell = document.createElement('section');
  shell.className = 'agfiles';
  shell.setAttribute('aria-label', 'Operations files');
  shell.innerHTML = `<header class="agfiles-head"><div><strong>Files</strong><span data-files-scope></span></div>
    <button type="button" class="agfiles-icon-btn" data-refresh title="Refresh folders and counts" aria-label="Refresh folders and counts">${icon('refresh')}</button></header>
    <div class="agfiles-searchrow">${searchField({placeholder: "Find a project, folder or file", value: saved.search || ''})}</div>
    <nav class="agfiles-crumbs" aria-label="File location"></nav>
    <div class="agfiles-layout"><div class="agfiles-tree" role="tree" aria-label="Operations folder tree"></div><section class="agfiles-detail" aria-label="Selected file or folder"></section></div>
    <footer class="agfiles-footer"><label class="agfiles-system"><input type="checkbox" role="switch" data-system ${s.system ? 'checked' : ''}><span>Show system files</span></label><span title="Open tasks · pending signoffs · subprojects">${icon('tasks')} Tasks ${icon('signoffs')} Signoffs ${icon('subprojects')} Subprojects</span></footer>`;
  host.replaceChildren(shell);
  const part = name => shell.querySelector(name);
  const tree = part('.agfiles-tree'), detail = part('.agfiles-detail'), crumbs = part('.agfiles-crumbs');
  const scrollBack = typeof agpadScrollBack === 'function' ? agpadScrollBack(tree, saved.scroll) : () => {};
  let viewerPath = null;
  const live = () => !s.closed && shell.isConnected;
  const parentOf = path => path.slice(0, Math.max(0, path.lastIndexOf('/')));
  const directoryEntry = path => ({path, name: path.split('/').pop() || 'Files', kind: 'directory'});
  const projectRow = entry => AGFILES_PROJECT_FOLDER.test(entry.path) && entry.kind === 'directory';
  const available = entry => ['directory', 'file'].includes(entry.kind);
  const names = new Map([['projects', 'Projects'], ['notes', 'Notes'], ['agents', 'Agent workspaces']]);
  const label = entry => names.get(entry.path) || entry.name;
  const shown = entry => s.system || !agentFilesIsSystem(entry);
  const inTree = entry => s.system || (shown(entry) && entry.kind === 'directory');
  const subfolders = path => (s.dirs.get(path)?.entries || []).filter(inTree);
  const alert = (message, attr, tag = 'div') => `<${tag} class="agfiles-status" role="alert">${esc(message)} <button type="button" ${attr}>Try again</button></${tag}>`;
  const more = (path, dir) => `<button type="button" class="agfiles-more" data-more="${esc(path)}" ${dir.loading ? 'disabled' : ''}>Show more (${dir.entries.length} of ${dir.total})</button>`;
  const read = async (url, signal, failure) => {
    const response = await fetch(url, {cache: 'no-store', signal, headers: {Accept: 'application/json'}});
    const body = await response.json();
    if (!response.ok || body.status !== 'ok') throw new Error(body.error?.message || failure);
    return body;
  };

  async function load(path, next = false) {
    let dir = s.dirs.get(path);
    if (dir?.loading || (!next && dir?.loaded)) return;
    dir ||= {entries: []};
    s.dirs.set(path, dir);
    dir.loading = true;
    dir.error = null;
    const generation = s.generation, controller = new AbortController();
    const current = () => live() && generation === s.generation;
    s.controllers.add(controller);
    paint();
    try {
      const params = new URLSearchParams({path, hidden: s.system ? '1' : '0'});
      if (next && dir.next_cursor) params.set('cursor', dir.next_cursor);
      const {data} = await read(`/api/root/files/directory?${params}`, controller.signal, 'This folder could not be loaded.');
      if (!current()) return;
      const entries = next ? [...new Map([...dir.entries, ...data.entries].map(entry => [entry.path, entry])).values()] : data.entries;
      Object.assign(dir, data, {entries, loaded: true});
    } catch (error) {
      if (current() && error.name !== 'AbortError') dir.error = error?.message || 'This folder could not be loaded.';
    } finally {
      s.controllers.delete(controller);
      if (current()) { dir.loading = false; paint(); }
    }
  }

  function row(entry, level, flat = false) {
    const folder = entry.kind === 'directory', expanded = s.expanded.has(entry.path), blocked = !available(entry);
    const selected = s.selected.path === entry.path, loaded = s.dirs.get(entry.path);
    const leaf = folder && !s.system && loaded?.loaded && !loaded.next_cursor && !subfolders(entry.path).length;
    const count = entry.path === 'projects' && loaded?.loaded ? `<small class="agfiles-count">${subfolders('projects').length}</small>` : '';
    const title = blocked ? `${entry.path} — ${entry.kind === 'symlink' ? 'symbolic links are not followed' : 'special files cannot be opened'}` : entry.path;
    return `<div class="agfiles-row${selected ? ' selected' : ''}${blocked ? ' unavailable' : ''}" role="treeitem" aria-level="${level + 1}" aria-selected="${selected}" ${folder ? `aria-expanded="${expanded}"` : ''} ${blocked ? 'aria-disabled="true"' : ''} tabindex="-1" data-row="${esc(entry.path)}" style="--depth:${flat ? 0 : level}" title="${esc(title)}">
      ${folder && !flat && !leaf ? `<button type="button" tabindex="-1" class="agfiles-toggle${expanded ? ' expanded' : ''}" data-toggle="${esc(entry.path)}" aria-label="${expanded ? 'Collapse' : 'Expand'} ${esc(entry.name)}">${icon('chevron')}</button>` : '<span class="agfiles-indent"></span>'}
      <button type="button" tabindex="-1" class="agfiles-name" data-select="${esc(entry.path)}" ${blocked ? 'disabled' : ''}>${agentFilesEntryIcon(entry)}<span>${esc(label(entry))}${flat ? `<small>${esc(parentOf(entry.path) || 'Files')}</small>` : ''}</span>${count}</button>${projectRow(entry) ? agentFilesMetrics(entry.project) : ''}</div>`;
  }
  function branch(path, depth) {
    const dir = s.dirs.get(path);
    if (!dir) return '';
    const entries = dir.entries.filter(inTree);
    if (!path && !s.system) entries.sort((x, y) => (y.path === 'projects') - (x.path === 'projects'));
    let html = entries.map(entry => row(entry, depth) + (entry.kind === 'directory' && s.expanded.has(entry.path) ? `<div role="group">${branch(entry.path, depth + 1)}</div>` : '')).join('');
    if (dir.loading) html += '<div class="agfiles-status" role="status">Loading…</div>';
    if (dir.error) html += alert(dir.error, `data-retry="${esc(path)}"`);
    if (s.system && dir.loaded && !dir.entries.length && !dir.loading) html += '<div class="agfiles-status">This folder is empty.</div>';
    if (dir.next_cursor && (s.system || subfolders(path).length)) html += more(path, dir);
    if (dir.skipped) html += `<div class="agfiles-status">${dir.skipped} unsupported file name(s) omitted.</div>`;
    return html;
  }
  function findEntry(path) {
    for (const list of [s.found?.entries || [], ...[...s.dirs.values()].map(dir => dir.entries)]) {
      const match = list.find(entry => entry.path === path);
      if (match) return match;
    }
    return directoryEntry(path);
  }
  function searchRows() {
    if (s.filter.length < AGFILES_SEARCH_LETTERS) return '<div class="agfiles-status">Type one more letter to search.</div>';
    if (!s.found) return '<div class="agfiles-status" role="status">Searching…</div>';
    if (s.found.error) return alert(s.found.error, 'data-search-retry');
    const {entries, truncated} = s.found;
    return (entries.map(entry => row(entry, 0, true)).join('') || `<div class="agfiles-status">No file or folder matches.${s.system ? '' : ' System files are not searched.'}</div>`)
      + (truncated ? '<div class="agfiles-status">There may be more. Type more letters to narrow it.</div>' : '');
  }
  function search(text) {
    s.filter = text;
    s.found = null;
    clearTimeout(s.searchTimer);
    s.searchControl?.abort();
    const run = ++s.searchRun;
    paintTree();
    if (text.length < AGFILES_SEARCH_LETTERS) return;
    s.searchTimer = setTimeout(async () => {
      const controller = s.searchControl = new AbortController();
      let found;
      try {
        const {data} = await read(`/api/root/files/search?${new URLSearchParams({q: text, hidden: s.system ? '1' : '0'})}`, controller.signal, 'Could not search the files.');
        found = {entries: data.entries.filter(entry => s.system || !agentFilesInSystem(entry.path) && shown(entry)), truncated: data.truncated};
      } catch (error) { found = {entries: [], error: error?.message || 'Could not search the files.'}; }
      if (live() && run === s.searchRun) { s.found = found; paintTree(); }
    }, AGFILES_SEARCH_WAIT_MS);
  }
  const treeRows = () => [...tree.querySelectorAll('[data-row]')];
  function paintTree() {
    const focused = tree.contains(document.activeElement) ? document.activeElement.closest('[data-row]')?.dataset.row : null;
    const scroll = tree.scrollTop;
    tree.innerHTML = s.filter ? searchRows() : branch('', 0);
    const rows = treeRows();
    const current = rows.find(node => node.dataset.row === (focused || s.selected.path)) || rows[0];
    if (current) { current.tabIndex = 0; if (focused) current.focus({preventScroll: true}); }
    tree.scrollTop = scroll;
    scrollBack();
  }
  function paintCrumbs() {
    const parts = s.selected.path.split('/').filter(Boolean);
    crumbs.innerHTML = `<button type="button" data-folder="">Files</button>${parts.map((name, i) => `${icon('chevron')}<button type="button" data-folder="${esc(parts.slice(0, i + 1).join('/'))}" ${i === parts.length - 1 ? 'disabled aria-current="location"' : ''}>${esc(i ? name : label({path: name, name}))}</button>`).join('')}`;
  }
  function paintDetail() {
    const entry = s.selected;
    if (entry.kind === 'file') {
      if (viewerPath === entry.path) return;
      viewerPath = entry.path;
      const url = `/files/view?${new URLSearchParams({path: entry.path})}`;
      detail.innerHTML = `<div class="agfiles-file-tools"><button type="button" data-copy>${icon('copy')} Copy path</button><a href="${esc(url)}" target="_blank" rel="noopener noreferrer" title="Open file viewer" aria-label="Open file viewer">${icon('external')}</a></div>`;
      const frame = document.createElement('iframe');
      frame.className = 'agfiles-viewer';
      frame.title = `Preview: ${entry.name}`;
      frame.referrerPolicy = 'no-referrer';
      frame.src = url + '#explorer';
      detail.append(frame);
      return;
    }
    viewerPath = null;
    const dir = s.dirs.get(entry.path), project = dir?.project || findEntry(entry.path)?.project;
    const description = project?.description || new Map([['projects', 'Project folders, notes, plans and code.'], ['notes', 'Your notes.'], ['agents', 'Working files and notes from your agents.'],
      ['', s.system ? 'Every operations folder, including system files.' : 'Your projects and notes.']]).get(entry.path) || 'Select a file to read its contents.';
    const children = (dir?.entries || []).filter(shown), hidden = (dir?.entries.length || 0) - children.length;
    detail.innerHTML = `<div class="agfiles-folder-head"><div class="agfiles-folder-icon">${agentFilesEntryIcon(entry)}</div><h2>${esc(projectRow(entry) && project ? project.name : label(entry))}</h2><p>${esc(description)}</p>${projectRow(entry) ? agentFilesMetrics(project) : ''}<div class="agfiles-folder-path">${esc(entry.path || 'operations/')}</div></div>
      <div class="agfiles-folder-items"><div class="agfiles-section-title">In this folder <span>${dir?.loaded ? children.length + (dir.next_cursor ? '+' : '') : ''}</span></div>
      ${children.map(child => `<button type="button" class="agfiles-child" data-select="${esc(child.path)}" ${available(child) ? '' : 'disabled'}>${agentFilesEntryIcon(child)}<span>${esc(child.name)}</span><small>${child.kind === 'file' ? agentFilesSize(child.size) : child.kind === 'directory' ? 'Folder' : child.kind}</small></button>`).join('')}
      ${dir?.loading ? '<p class="agfiles-status" role="status">Loading…</p>' : ''}${dir?.error ? alert(dir.error, `data-retry="${esc(entry.path)}"`, 'p') : ''}
      ${dir?.loaded && !children.length && !dir.next_cursor ? '<p class="agfiles-status">This folder is empty.</p>' : ''}
      ${dir?.next_cursor ? more(entry.path, dir) : ''}
      ${hidden > 0 ? `<p class="agfiles-hidden-note">${hidden} system ${hidden === 1 ? 'item' : 'items'} hidden here. <button type="button" data-show-system>Show system files</button></p>` : ''}</div>`;
  }
  function paint() {
    if (!live()) return;
    part('[data-files-scope]').textContent = s.system ? 'Every operations folder, including system files' : 'Projects and notes';
    paintTree();
    paintCrumbs();
    paintDetail();
  }
  const open = path => { s.expanded.add(path); load(path); };
  function select(path) {
    const entry = findEntry(path);
    if (!available(entry)) return;
    s.selected = entry;
    for (let parent = parentOf(path); parent; parent = parentOf(parent)) open(parent);
    if (entry.kind === 'directory') open(path);
    paint();
  }
  function toggle(path) {
    if (s.expanded.has(path)) s.expanded.delete(path); else open(path);
    paintTree();
  }
  async function refresh() {
    if (s.filter) search(s.filter);
    const generation = ++s.generation;
    for (const controller of s.controllers) controller.abort();
    s.dirs.clear();
    viewerPath = null;
    const queue = [...new Set(['', ...s.expanded, s.selected.kind === 'directory' ? s.selected.path : parentOf(s.selected.path)])];
    await Promise.all(Array.from({length: Math.min(4, queue.length)}, async () => {
      while (queue.length && live() && s.generation === generation) await load(queue.shift());
    }));
  }
  const leaveSystem = () => { if (!s.system && agentFilesInSystem(s.selected.path)) s.selected = directoryEntry('projects'); };
  const setSystem = on => { s.system = on; leaveSystem(); refresh(); };
  shell.addEventListener('click', async event => {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    const has = name => button.hasAttribute(`data-${name}`), {dataset} = button;
    if (has('toggle')) toggle(dataset.toggle);
    else if (has('select')) select(dataset.select);
    else if (has('folder')) select(dataset.folder);
    else if (has('more')) load(dataset.more, true);
    else if (has('retry')) { const dir = s.dirs.get(dataset.retry); if (dir) dir.loaded = false; load(dataset.retry, !!dir?.next_cursor); }
    else if (has('search-retry')) search(s.filter);
    else if (has('show-system')) { part('[data-system]').checked = true; setSystem(true); }
    else if (has('refresh')) { button.disabled = true; try { await refresh(); } finally { button.disabled = false; } }
    else if (has('copy')) void copyFrom(button, s.selected.path);
  });
  tree.addEventListener('keydown', event => {
    const current = event.target.closest('[data-row]');
    if (!current) return;
    const rows = treeRows(), i = rows.indexOf(current), path = current.dataset.row, {key} = event;
    let next;
    if (key === 'ArrowDown') next = rows[Math.min(i + 1, rows.length - 1)];
    else if (key === 'ArrowUp') next = rows[Math.max(i - 1, 0)];
    else if (key === 'Home') next = rows[0];
    else if (key === 'End') next = rows.at(-1);
    else if (key === 'ArrowRight' && findEntry(path).kind === 'directory') {
      if (!s.expanded.has(path)) toggle(path); else next = rows[i + 1];
    } else if (key === 'ArrowLeft') {
      if (s.expanded.has(path)) toggle(path); else next = rows.find(node => node.dataset.row === parentOf(path));
    } else if (key === 'Enter' || key === ' ') select(path);
    else return;
    event.preventDefault();
    if (next) { rows.forEach(node => node.tabIndex = -1); next.tabIndex = 0; next.focus(); }
  });
  part('input[type=search]').addEventListener('input', event => { const text = event.target.value.trim(); if (text !== s.filter) search(text); });
  part('[data-system]').addEventListener('change', event => setSystem(event.target.checked));
  leaveSystem();
  p.workspaceDispose = () => {
    p.filesState = {selected: s.selected, expanded: [...s.expanded], system: s.system, search: part('input[type=search]').value.trim(), scroll: tree.scrollTop};
    s.closed = true;
    host.classList.remove('agfiles-host');
    clearTimeout(s.searchTimer);
    s.searchControl?.abort();
    for (const controller of s.controllers) controller.abort();
  };
  refresh();
}
