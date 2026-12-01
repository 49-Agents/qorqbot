// Signoff attachments: the files, tables and Task records a Signoff's own text links to, shown under its text as a row of
// pills (icon, name, kind). References come from the rendered safe links of the explanation and rationale alone (never an
// email body or a change preview), in order, once each, at most eight. Web links stay links; pictures already shown inline are
// skipped. Nothing is read until a pill (or its link in the text) is clicked: the attachment then covers the right pane it
// sits in (the Focus board, else the page) with its title, kind, an Open button and a minimize button, and reads its body
// through the same owner routes the standalone viewers use; a failure stays inside the cover. Minimize or Escape goes back to
// the Signoff and to the pill; reopening the pill keeps the body already read. One cover is open at a time. Every file, table
// and record value is untrusted text: it is set with textContent, except a Markdown file's server HTML, which is rebuilt
// through the allowlist below (the file viewer's).
const SG_ATTACH_MAX = 8, SG_ATTACH_ROWS = 50;
const SG_ATTACH_KIND = {file: 'File', table: 'Table', task: 'Record'};

function sgAttachNode(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

// The in-app references among a Signoff's rendered explanation/rationale links: [{href, kind, label, route}].
function sgAttachmentRefs(root) {
  const refs = [], seen = new Set();
  for (const link of root ? root.querySelectorAll('.sg-report a.safe-link, .sg-rationale a.safe-link') : []) {
    if (link.classList.contains('safe-image-link') || link.closest('.sg-attachments')) continue;
    // The href is renderSafeLinks' own validated output; each route parser below checks it again. It is not passed through
    // safeLinkUrl a second time, which would wrap a viewer link to a projects path into another viewer link.
    const href = link.getAttribute('href') || '';
    if (!href.startsWith('/') || href.startsWith('//') || seen.has(href)) continue;
    const url = new URL(href, location.origin);
    let ref = null;
    if (url.pathname === '/files/view' && url.searchParams.get('path')) ref = {kind: 'file', route: {search: url.search}};
    else if (url.pathname === '/tables/view') { const route = tableViewRoute(url.search); if (route) ref = {kind: 'table', route}; }
    else if (url.pathname === '/' && url.searchParams.has('open_task')) { const route = openTaskRoute(url.search); if (route && !route.invalid) ref = {kind: 'task', route}; }
    if (!ref) continue;
    seen.add(href);
    refs.push({...ref, href, label: link.textContent.trim() || SG_ATTACH_KIND[ref.kind]});
    if (refs.length >= SG_ATTACH_MAX) break;
  }
  return refs;
}

// ---- reads
const sgAttachDenied = error => [401, 403].includes(error?.httpStatus ?? error?.status) || ['forbidden', 'policy_denied', 'invalid_principal'].includes(error?.code);
const sgAttachFailure = (error, what) => sgAttachDenied(error) ? 'Only the owner can open this.' : `This ${what} could not be loaded.`;
async function sgAttachFile(action, search) {
  const response = await fetch(`/api/root/files/${action}${search}`, {headers: {Accept: 'application/json'}, cache: 'no-store'});
  let body = null;
  try { body = await response.json(); } catch (_) { body = null; }
  if (!response.ok || !body || body.status !== 'ok' || !body.data) throw Object.assign(new Error('failed'), {status: response.status, code: body?.error?.code});
  return body.data;
}
// Project operations route by slug; a reference with an id alone is read from the root route, which finds its project.
// A stated Project that is not known here is unavailable; it never falls back to another scope.
function sgAttachScope(projectId) {
  if (projectId === undefined) return {path: '/root/operations/', extra: {}};
  if (projectId === null) return {path: '/root/operations/', extra: {scope: 'global'}};
  const project = (typeof state !== 'undefined' ? state.projects || [] : []).find(b => b.id === projectId || b.project_id === projectId);
  if (!project?.slug) throw Object.assign(new Error('unavailable'), {code: 'not_found'});
  return {path: `/project/${encodeURIComponent(project.slug)}/operations/`, extra: {}, slug: project.slug};
}
const sgAttachCall = async (scope, op, args) => coreData(await post(scope.path + op, {...scope.extra, ...args}));

// ---- Markdown: server HTML rebuilt through the file viewer's allowlist (js/file-viewer.js)
const SG_ATTACH_MD_TAGS = new Set(['p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'ul', 'ol', 'li', 'blockquote', 'pre', 'code', 'em', 'strong', 's',
  'hr', 'br', 'table', 'thead', 'tbody', 'tr', 'th', 'td', 'details', 'summary', 'span', 'a']);
const SG_ATTACH_MD_DROP = new Set(['script', 'style', 'template', 'noscript', 'iframe', 'object', 'embed', 'svg', 'math', 'form', 'textarea']);
function sgAttachHref(href) {
  try {
    const url = new URL(href, location.origin);
    if (url.origin === location.origin) return url.pathname === '/files/view' && url.search ? url.pathname + url.search : null;
    return ['http:', 'https:', 'mailto:'].includes(url.protocol) ? url.href : null;
  } catch (_) { return null; }
}
function sgAttachRebuild(target, source) {
  for (const node of source.childNodes) {
    if (node.nodeType === Node.TEXT_NODE) { target.append(document.createTextNode(node.data)); continue; }
    if (node.nodeType !== Node.ELEMENT_NODE || SG_ATTACH_MD_DROP.has(node.localName)) continue;
    if (!SG_ATTACH_MD_TAGS.has(node.localName)) { sgAttachRebuild(target, node); continue; }
    let tag = node.localName, href = null;
    if (tag === 'a') { href = sgAttachHref(node.getAttribute('href') || ''); if (!href) tag = 'span'; }
    const copy = document.createElement(tag);
    if (href) { copy.setAttribute('href', href); copy.setAttribute('target', '_blank'); copy.setAttribute('rel', 'noopener noreferrer'); }
    sgAttachRebuild(copy, node);
    target.append(copy);
  }
}
function sgAttachMarkdown(html) {
  const article = sgAttachNode('div', 'sg-report sg-attachment-md');
  sgAttachRebuild(article, new DOMParser().parseFromString(String(html), 'text/html').body);
  return article;
}
const sgAttachCell = value => value == null ? '' : Array.isArray(value) ? value.map(sgAttachCell).join(', ') : typeof value === 'object' ? JSON.stringify(value) : String(value);
function sgAttachTable(head, rows) {
  const wrap = sgAttachNode('div', 'sg-attachment-table'), table = document.createElement('table');
  wrap.tabIndex = 0; wrap.setAttribute('role', 'region'); wrap.setAttribute('aria-label', 'Table preview');
  const tr = (cells, tag) => { const row = document.createElement('tr'); for (const cell of cells) { const c = sgAttachNode(tag, '', sgAttachCell(cell)); if (tag === 'th') c.scope = 'col'; row.append(c); } return row; };
  if (head) { const thead = document.createElement('thead'); thead.append(tr(head, 'th')); table.append(thead); }
  const tbody = document.createElement('tbody'); rows.forEach(cells => tbody.append(tr(cells, 'td'))); table.append(tbody);
  wrap.append(table);
  return wrap;
}

// ---- content per kind; each returns the nodes for the cover's body and sets its subtitle
async function sgAttachFileBody(ref, section) {
  const meta = await sgAttachFile('metadata', ref.route.search);
  section.setSubtitle(typeof meta.name === 'string' && meta.name !== ref.label ? meta.name : '');
  if (meta.preview_kind === 'image') {
    const src = safeImageSrc(ref.href);
    if (!src) return [sgAttachNode('p', 'sg-notice', 'This file cannot be shown here.')];
    const img = sgAttachNode('img', 'sg-attachment-image');
    img.alt = ref.label; img.decoding = 'async'; img.referrerPolicy = 'no-referrer'; img.src = src;
    img.onerror = () => img.replaceWith(sgAttachNode('p', 'sg-notice', 'This image could not be displayed.'));
    return [img];
  }
  // A PDF shows in the browser's own viewer, from the route that serves only files whose header says PDF.
  if (meta.preview_kind === 'pdf' && typeof meta.urls?.pdf === 'string' && meta.urls.pdf.startsWith('/api/root/files/pdf?')) {
    const frame = sgAttachNode('iframe', 'sg-attachment-pdf');
    frame.title = ref.label; frame.src = meta.urls.pdf;
    section.setTall?.();
    return [frame];
  }
  // A video plays from the route that serves only files whose own bytes say video, with seeking by byte ranges.
  if (meta.preview_kind === 'video' && typeof meta.urls?.video === 'string' && meta.urls.video.startsWith('/api/root/files/video?')) {
    const video = sgAttachNode('video', 'sg-attachment-video');
    video.controls = true; video.preload = 'metadata'; video.playsInline = true; video.src = meta.urls.video;
    video.onerror = () => video.replaceWith(sgAttachNode('p', 'sg-notice', 'This video could not be played.'));
    return [video];
  }
  if (meta.binary) return [sgAttachNode('p', 'sg-notice', 'This file cannot be shown here.')];
  const payload = await sgAttachFile('content', ref.route.search), out = [];
  if (payload.truncated) out.push(sgAttachNode('p', 'sg-notice', 'Only the first part of this file is shown.'));
  if (payload.kind === 'markdown' && payload.html != null) out.push(sgAttachMarkdown(payload.html));
  else if (payload.kind === 'csv' && Array.isArray(payload.rows)) { const [head, ...rows] = payload.rows; out.push(sgAttachTable(head, rows)); }
  else if (['markdown', 'text'].includes(payload.kind) && typeof payload.text === 'string') out.push(sgAttachNode('pre', 'sg-attachment-text', payload.text));
  else return [sgAttachNode('p', 'sg-notice', 'This file cannot be shown here.')];
  return out;
}
async function sgAttachTableBody(ref, section) {
  const scope = sgAttachScope(ref.route.projectId);
  const table = (await sgAttachCall(scope, 'tables_get', {table_id: ref.route.tableId})).table;
  if (!table || !Array.isArray(table.columns)) throw new Error('invalid');
  const crm = table.table_kind === 'crm';
  section.setSubtitle(`${crm ? 'CRM · ' : ''}${typeof table.title === 'string' && table.title !== ref.label ? table.title : ''}`.replace(/ · $/, ''));
  const page = await sgAttachCall(scope, crm ? 'crm_entries_list' : 'tables_rows_list', {table_id: table.id || ref.route.tableId, limit: SG_ATTACH_ROWS,
    ...(crm ? {include_archived: false, include_removed: false} : {})});
  if (!Array.isArray(page.items)) throw new Error('invalid');
  if (!page.items.length) return [sgAttachNode('p', 'sg-notice', 'This table has no rows.')];
  const value = (row, column) => row.cells && Object.hasOwn(row.cells, column.id) ? row.cells[column.id] : null;
  const stages = new Map((table.crm_config?.stages || []).map(stage => [stage.id, stage.name]));
  const head = crm ? ['Record', ...table.columns.map(c => c.name), 'Stage', 'Task state'] : table.columns.map(c => c.name);
  const rows = page.items.map(row => !crm ? table.columns.map(c => value(row, c))
    : row.unavailable || !row.record ? ['Unavailable record', ...table.columns.map(() => ''), '', '']
    : [row.record.title || row.record.name || row.record_ref?.id, ...table.columns.map(c => value(row, c)), stages.get(row.stage_id) || '', row.record.status]);
  const out = [sgAttachTable(head, rows)], total = Number.isInteger(table.row_count) ? table.row_count : null;
  if (page.next_cursor || (total != null && total > rows.length)) {
    const more = sgAttachNode('p', 'sg-notice sg-attachment-more', total != null && total > rows.length ? `${total - rows.length} more rows — ` : 'More rows — ');
    const open = sgAttachNode('button', 'sg-command', 'Open'); open.type = 'button'; open.onclick = () => section.open();
    more.append(open); out.push(more);
  }
  return out;
}
async function sgAttachTaskBody(ref, section) {
  const scope = sgAttachScope(ref.route.projectId);
  const task = (await sgAttachCall(scope, 'tasks_get', {task_id: ref.route.taskId})).task;
  if (!task || String(task.id) !== String(ref.route.taskId)) throw Object.assign(new Error('missing'), {code: 'not_found'});
  section.record = {task, slug: scope.slug || null};
  section.setSubtitle(typeof task.title === 'string' && task.title !== ref.label ? task.title : '');
  const fields = sgAttachNode('dl', 'sg-attachment-fields');
  const field = (label, value) => { const text = sgAttachCell(value).trim(); if (!text) return; fields.append(sgAttachNode('dt', '', label), sgAttachNode('dd', '', text)); };
  field('Title', task.title); field('Task type', task.task_type); field('Task state', task.status);
  const profile = task.customer_profile && typeof task.customer_profile === 'object' ? task.customer_profile : {};
  for (const [key, label] of [['company', 'Company'], ['contact_name', 'Contact name'], ['email', 'Email'], ['phone', 'Phone'], ['website', 'Website']]) field(label, profile[key]);
  const out = [fields];
  if (typeof task.overview === 'string' && task.overview.trim()) {
    const overview = sgAttachNode('div', 'sg-report sg-attachment-overview');
    if (typeof chatViewMarkdown === 'function') overview.innerHTML = chatViewMarkdown(task.overview); else overview.textContent = task.overview;
    out.push(overview);
  }
  return out;
}

// ---- opening a reference in full
async function sgAttachOpen(ref, section) {
  const fallback = () => { window.open(ref.href, '_blank', 'noopener'); };
  try {
    if (ref.kind === 'file' && typeof agentFilePreviewOpen === 'function' && await agentFilePreviewOpen({href: ref.href, title: ref.label})) return;
    if (ref.kind === 'task' && typeof agentOpenRecordReference === 'function') {
      const task = section.record?.task, projectId = ref.route.projectId !== undefined ? ref.route.projectId : task ? task.project_id ?? null : undefined;
      if (projectId !== undefined && await agentOpenRecordReference({type: 'task', id: ref.route.taskId, project_id: projectId, project_slug: section.record?.slug || undefined,
        label: task?.title, task_type: task?.task_type, state: task?.status, can_thread: true})) return;
    }
  } catch (_) { /* The viewer page still opens it. */ }
  fallback();
}

// The pill's icon and kind word: the chat's file glyphs and kinds for a file (by its path's extension), the chat's table and
// Task glyphs for a table and a record. Icons are fixed markup; nothing from the reference reaches innerHTML.
function sgAttachFace(ref) {
  const svg = body => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${body}</svg>`;
  const icons = typeof CHAT_VIEW_ICONS === 'object' && CHAT_VIEW_ICONS ? CHAT_VIEW_ICONS : {};
  if (ref.kind === 'table') return {icon: icons.table || '', kind: 'Table'};
  if (ref.kind === 'task') return {icon: icons.task || '', kind: 'Record'};
  const path = new URLSearchParams(ref.route.search).get('path') || '', name = path.split('/').pop() || ref.label;
  const kind = typeof chatViewFileKind === 'function' ? chatViewFileKind(name) : ['file', 'File'];
  const glyphs = typeof CHAT_VIEW_FILE_ICONS === 'object' && CHAT_VIEW_FILE_ICONS ? CHAT_VIEW_FILE_ICONS : null;
  return {icon: glyphs ? svg(glyphs[kind[0]] || glyphs.file) : '', kind: kind[1]};
}

function sgAttachPill(ref) {
  const face = sgAttachFace(ref), pill = sgAttachNode('button', 'sg-attachment-pill');
  pill.type = 'button'; pill.dataset.sgAttachment = ref.href; pill.dataset.kind = ref.kind;
  pill.setAttribute('aria-label', `Open ${face.kind}: ${ref.label}`); pill.setAttribute('aria-haspopup', 'dialog');
  const icon = sgAttachNode('span', 'sg-attachment-pill-icon'); icon.setAttribute('aria-hidden', 'true'); icon.innerHTML = face.icon;
  pill.append(icon, sgAttachNode('span', 'sg-attachment-pill-name', ref.label), sgAttachNode('span', 'sg-attachment-pill-kind', face.kind));
  pill.title = ref.label;
  pill.onclick = event => { event.stopPropagation(); sgAttachShow(ref, pill, face.kind); };
  return pill;
}

// The cover for one reference, built on its first open: a header with its names, Open and minimize, and its body, which
// is read now. A read that failed is read again on the next open; one that worked is kept.
const SG_ATTACH_SHRINK = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 14h6v6M20 10h-6V4M14 10l7-7M3 21l7-7"/></svg>';
function sgAttachCover(ref, kind) {
  const section = sgAttachNode('section', 'sg-attachment sg-attachment-full');
  section.dataset.sgAttachment = ref.href; section.dataset.kind = ref.kind; section.tabIndex = -1;
  section.setAttribute('role', 'dialog'); section.setAttribute('aria-label', `${kind}: ${ref.label}`);
  const head = sgAttachNode('header', 'sg-attachment-head'), names = sgAttachNode('div', 'sg-attachment-names');
  const subtitle = sgAttachNode('small', 'sg-attachment-sub');
  names.append(sgAttachNode('strong', 'sg-attachment-title', ref.label), sgAttachNode('span', 'sg-attachment-kind', kind), subtitle);
  const open = sgAttachNode('button', 'sg-command sg-attachment-open', 'Open'); open.type = 'button';
  open.setAttribute('aria-label', `Open ${ref.label} in its own viewer`);
  const min = sgAttachNode('button', 'sg-attachment-min'); min.type = 'button'; min.innerHTML = SG_ATTACH_SHRINK;
  min.setAttribute('aria-label', 'Minimize'); min.title = 'Minimize';
  head.append(names, open, min);
  const body = sgAttachNode('div', 'sg-attachment-body');
  body.append(sgAttachNode('p', 'sg-notice', 'Loading…'));
  section.append(head, body);
  const control = {setSubtitle: text => { subtitle.textContent = text ? `· ${text}` : ''; }, setTall: () => body.classList.add('sg-attachment-body-pdf'),
    open: () => sgAttachOpen(ref, control), record: null, section, min, failed: false};
  open.onclick = event => { event.stopPropagation(); void control.open(); };
  const reader = ref.kind === 'file' ? sgAttachFileBody : ref.kind === 'table' ? sgAttachTableBody : sgAttachTaskBody;
  const what = ref.kind === 'file' ? 'file' : ref.kind === 'table' ? 'table' : 'record';
  Promise.resolve().then(() => reader(ref, control)).then(nodes => body.replaceChildren(...nodes),
    error => { control.failed = true; body.replaceChildren(sgAttachNode('p', 'sg-notice sg-attachment-error', sgAttachFailure(error, what))); });
  return control;
}

// The open cover, if any: {close(refocus)}. It covers the pane its pill sits in and follows that pane's size while open.
let sgAttachOpenCover = null;
function sgAttachShow(ref, pill, kind) {
  sgAttachOpenCover?.close(false);
  if (!pill._sgCover || pill._sgCover.failed) pill._sgCover = sgAttachCover(ref, kind);
  const {section, min} = pill._sgCover, host = pill.closest('.sg-attachments') || pill.parentNode;
  const pane = () => pill.closest('.agfocus') || pill.closest('.tbody') || document.documentElement;
  // The pane is measured in screen pixels, but the cover's own lengths are scaled by the CSS zoom it sits under (the page's
  // text size times the pane's own zoom), so they are divided by that zoom; otherwise the cover sat off to one side and
  // overflowed at any zoom other than 1.
  const place = () => {
    const box = pane().getBoundingClientRect(), zoom = section.currentCSSZoom || 1;
    const top = Math.max(0, box.top), left = Math.max(0, box.left);
    Object.assign(section.style, {top: `${top / zoom}px`, left: `${left / zoom}px`,
      width: `${Math.min(box.width, innerWidth - left) / zoom}px`, height: `${Math.min(box.height, innerHeight - top) / zoom}px`});
  };
  const onKey = event => { if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); cover.close(true); } };
  const resize = new ResizeObserver(place);
  // A Signoff that closes or rerenders takes its pill out of the page; the cover goes with it.
  const gone = new MutationObserver(() => { if (!pill.isConnected) cover.close(false); });
  const cover = {close(refocus) {
    if (sgAttachOpenCover !== cover) return;
    sgAttachOpenCover = null;
    resize.disconnect(); gone.disconnect();
    removeEventListener('resize', place); section.removeEventListener('keydown', onKey);
    section.remove();
    if (refocus && pill.isConnected) pill.focus({preventScroll: true});
  }};
  sgAttachOpenCover = cover;
  min.onclick = event => { event.stopPropagation(); cover.close(true); };
  host.append(section);
  place();
  resize.observe(pane()); addEventListener('resize', place); section.addEventListener('keydown', onKey);
  gone.observe(document.body, {childList: true, subtree: true});
  section.focus({preventScroll: true});
}

// Mounts (or keeps) the attachments for a Signoff detail: `host` is its attachments area, `source` the rendered preview.
// The same references keep their pills (and any body already read); changed references replace them.
function sgAttachmentsMount(host, source) {
  if (!host) return;
  const refs = sgAttachmentRefs(source), key = refs.map(ref => ref.href).join('\n');
  if (host._sgAttachKey === key) return;
  host._sgAttachKey = key;
  host.replaceChildren();
  host.hidden = !refs.length;
  if (!refs.length) return;
  const row = sgAttachNode('div', 'sg-attachment-pills');
  row.append(...refs.map(sgAttachPill));
  host.append(sgAttachNode('h3', 'sg-attachments-heading', 'Attachments'), row);
}
function sgAttachmentsClear(host) { if (host) { host._sgAttachKey = ''; host.replaceChildren(); host.hidden = true; } }

// A plain click on a reference in a Signoff's text opens its attachment, as its pill does, not a new tab. Modified and middle
// clicks keep the browser's default. It runs before safe-links' document capture, which stops the event from reaching anything
// below it.
window.addEventListener('click', event => {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const link = event.target instanceof Element ? event.target.closest('.sg-detail a.safe-link') : null;
  if (!link || link.closest('.sg-attachments')) return;
  const href = link.getAttribute('href'), detail = link.closest('.sg-detail');
  const pill = href && [...detail.querySelectorAll('.sg-attachments button.sg-attachment-pill')].find(node => node.dataset.sgAttachment === href);
  if (!pill) return;
  event.preventDefault();
  pill.click();
}, true);
