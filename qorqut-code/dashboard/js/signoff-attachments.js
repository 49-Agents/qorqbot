const SG_ATTACH_MAX = 8, SG_ATTACH_ROWS = 50;
const SG_ATTACH_KIND = {file: 'File', table: 'Table', task: 'Record'};

// Only explanation and rationale links count, never an email body or a change preview.
function sgAttachmentRefs(root) {
  const refs = [], seen = new Set();
  for (const link of root?.querySelectorAll('.sg-report a.safe-link, .sg-rationale a.safe-link') || []) {
    // renderSafeLinks already validated the href; safeLinkUrl again would double-wrap a viewer link
    const href = link.getAttribute('href') || '';
    if (link.classList.contains('safe-image-link') || link.closest('.sg-attachments')
      || !href.startsWith('/') || href.startsWith('//') || seen.has(href)) continue;
    const {pathname, search, searchParams} = new URL(href, location.origin);
    let kind, route;
    if (pathname === '/files/view' && searchParams.get('path')) [kind, route] = ['file', {search}];
    else if (pathname === '/tables/view') [kind, route] = ['table', tableViewRoute(search)];
    else if (pathname === '/' && searchParams.has('open_task')) [kind, route] = ['task', openTaskRoute(search)];
    if (!route || route.invalid) continue;
    seen.add(href);
    refs.push({kind, route, href, label: link.textContent.trim() || SG_ATTACH_KIND[kind]});
    if (refs.length >= SG_ATTACH_MAX) break;
  }
  return refs;
}

const sgAttachDenied = error => [401, 403].includes(error?.httpStatus ?? error?.status)
  || ['forbidden', 'policy_denied', 'invalid_principal'].includes(error?.code);
const sgAttachFailure = (error, what) => sgAttachDenied(error) ? 'Only the owner can open this.' : `This ${what} could not be loaded.`;
async function sgAttachFile(action, search) {
  const response = await fetch(`/api/root/files/${action}${search}`, {headers: {Accept: 'application/json'}, cache: 'no-store'});
  let body = null;
  try { body = await response.json(); } catch (_) { /* not JSON */ }
  if (!response.ok || body?.status !== 'ok' || !body.data)
    throw Object.assign(new Error('failed'), {status: response.status, code: body?.error?.code});
  return body.data;
}
// projectId: undefined lets the root route find the project, null is Global; an unknown project never falls back.
function sgAttachScope(projectId) {
  if (projectId === undefined) return {path: '/root/operations/', extra: {}};
  if (projectId === null) return {path: '/root/operations/', extra: {scope: 'global'}};
  const projects = typeof state !== 'undefined' && state.projects || [];
  const slug = projects.find(b => b.id === projectId || b.project_id === projectId)?.slug;
  if (!slug) throw Object.assign(new Error('unavailable'), {code: 'not_found'});
  return {path: `/project/${encodeURIComponent(slug)}/operations/`, extra: {}, slug};
}
const sgAttachCall = async (scope, op, args) => coreData(await post(scope.path + op, {...scope.extra, ...args}));

const SG_ATTACH_MD_TAGS = new Set('p h1 h2 h3 h4 h5 h6 ul ol li blockquote pre code em strong s hr br table thead tbody tr th td details summary span a'.split(' '));
const SG_ATTACH_MD_DROP = new Set('script style template noscript iframe object embed svg math form textarea'.split(' '));
function sgAttachHref(href) {
  try {
    const url = new URL(href, location.origin);
    if (url.origin === location.origin) return url.pathname === '/files/view' && url.search ? url.pathname + url.search : null;
    return /^(https?|mailto):$/.test(url.protocol) ? url.href : null;
  } catch (_) { return null; }
}
// Copies server HTML through the allowlist: unknown tags are unwrapped, no attribute survives but a checked link.
function sgAttachRebuild(target, source) {
  for (const node of source.childNodes) {
    const {nodeType, localName} = node;
    if (nodeType === Node.TEXT_NODE) target.append(document.createTextNode(node.data));
    else if (nodeType !== Node.ELEMENT_NODE || SG_ATTACH_MD_DROP.has(localName)) continue;
    else if (!SG_ATTACH_MD_TAGS.has(localName)) sgAttachRebuild(target, node);
    else {
      const href = localName === 'a' && sgAttachHref(node.getAttribute('href') || '');
      const copy = document.createElement(localName === 'a' && !href ? 'span' : localName);
      if (href) {
        copy.setAttribute('href', href);
        copy.setAttribute('target', '_blank');
        copy.setAttribute('rel', 'noopener noreferrer');
      }
      sgAttachRebuild(copy, node);
      target.append(copy);
    }
  }
}
function sgAttachMarkdown(html) {
  const article = elt('div', 'sg-report sg-attachment-md');
  sgAttachRebuild(article, new DOMParser().parseFromString(String(html), 'text/html').body);
  return article;
}
const sgAttachCell = value => value == null ? '' : Array.isArray(value) ? value.map(sgAttachCell).join(', ')
  : typeof value === 'object' ? JSON.stringify(value) : String(value);
function sgAttachTable(head, rows) {
  const wrap = elt('div', 'sg-attachment-table'), table = document.createElement('table');
  wrap.tabIndex = 0;
  wrap.setAttribute('role', 'region');
  wrap.setAttribute('aria-label', 'Table preview');
  const section = (name, tag, lines) => {
    const part = document.createElement(name);
    for (const line of lines) {
      const row = document.createElement('tr');
      for (const value of line) {
        const cell = elt(tag, '', sgAttachCell(value));
        if (tag === 'th') cell.scope = 'col';
        row.append(cell);
      }
      part.append(row);
    }
    table.append(part);
  };
  if (head) section('thead', 'th', [head]);
  section('tbody', 'td', rows);
  wrap.append(table);
  return wrap;
}

async function sgAttachFileBody(ref, section) {
  const meta = await sgAttachFile('metadata', ref.route.search);
  section.setSubtitle(typeof meta.name === 'string' && meta.name !== ref.label ? meta.name : '');
  const notice = text => elt('p', 'sg-notice', text), unshown = () => [notice('This file cannot be shown here.')];
  // the pdf and video routes serve only files whose own bytes say so
  const served = kind => {
    const url = meta.preview_kind === kind && meta.urls?.[kind];
    return typeof url === 'string' && url.startsWith(`/api/root/files/${kind}?`) ? url : null;
  };
  if (meta.preview_kind === 'html') {
    // The owner viewer handles sandboxing, embedded images, source and truncated files.
    const frame = elt('iframe', 'sg-attachment-html');
    Object.assign(frame, {title: ref.label, referrerPolicy: 'no-referrer', src: '/files/view' + ref.route.search});
    section.setTall?.();
    return [frame];
  }
  if (meta.preview_kind === 'image') {
    const src = safeImageSrc(ref.href);
    if (!src) return unshown();
    const img = elt('img', 'sg-attachment-image');
    Object.assign(img, {alt: ref.label, decoding: 'async', referrerPolicy: 'no-referrer', src});
    img.onerror = () => img.replaceWith(notice('This image could not be displayed.'));
    return [img];
  }
  const pdf = served('pdf'), clip = served('video');
  if (pdf) {
    const frame = elt('iframe', 'sg-attachment-pdf');
    frame.dataset.nativePdf = '';
    Object.assign(frame, {title: ref.label, src: pdf});
    section.setTall?.();
    return [frame];
  }
  if (clip) {
    const video = elt('video', 'sg-attachment-video');
    // #t makes Safari on a phone show a picture before Play
    Object.assign(video, {controls: true, preload: 'metadata', playsInline: true, src: `${clip}#t=0.001`});
    video.onerror = () => video.replaceWith(notice('This video could not be played.'));
    return [video];
  }
  if (meta.binary) return unshown();
  const {kind, html, rows, text, truncated} = await sgAttachFile('content', ref.route.search);
  const out = truncated ? [notice('Only the first part of this file is shown.')] : [];
  if (kind === 'markdown' && html != null) out.push(sgAttachMarkdown(html));
  else if (kind === 'csv' && Array.isArray(rows)) out.push(sgAttachTable(rows[0], rows.slice(1)));
  else if ((kind === 'markdown' || kind === 'text') && typeof text === 'string') out.push(elt('pre', 'sg-attachment-text', text));
  else return unshown();
  return out;
}
async function sgAttachTableBody(ref, section) {
  const scope = sgAttachScope(ref.route.projectId), {tableId} = ref.route;
  const {table} = await sgAttachCall(scope, 'tables_get', {table_id: tableId});
  if (!table || !Array.isArray(table.columns)) throw new Error('invalid');
  const crm = table.table_kind === 'crm';
  const title = typeof table.title === 'string' && table.title !== ref.label ? table.title : '';
  section.setSubtitle(`${crm ? 'CRM · ' : ''}${title}`.replace(/ · $/, ''));
  const page = await sgAttachCall(scope, crm ? 'crm_entries_list' : 'tables_rows_list',
    {table_id: table.id || tableId, limit: SG_ATTACH_ROWS, ...(crm ? {include_archived: false, include_removed: false} : {})});
  if (!Array.isArray(page.items)) throw new Error('invalid');
  if (!page.items.length) return [elt('p', 'sg-notice', 'This table has no rows.')];
  const names = table.columns.map(column => column.name);
  const cells = row => table.columns.map(column => row.cells && Object.hasOwn(row.cells, column.id) ? row.cells[column.id] : null);
  const stages = new Map((table.crm_config?.stages || []).map(stage => [stage.id, stage.name]));
  const entry = row => row.unavailable || !row.record ? ['Unavailable record', ...names.map(() => ''), '', '']
    : [row.record.title || row.record.name || row.record_ref?.id, ...cells(row), stages.get(row.stage_id) || '', row.record.status];
  const rows = page.items.map(crm ? entry : cells);
  const out = [sgAttachTable(crm ? ['Record', ...names, 'Stage', 'Task state'] : names, rows)];
  const total = Number.isInteger(table.row_count) ? table.row_count : null;
  if (page.next_cursor || total > rows.length) {
    const more = elt('p', 'sg-notice sg-attachment-more', total > rows.length ? `${total - rows.length} more rows — ` : 'More rows — ');
    const open = elt('button', 'btn-line btn-sm', 'Open');
    open.type = 'button';
    open.onclick = () => section.open();
    more.append(open);
    out.push(more);
  }
  return out;
}
async function sgAttachTaskBody(ref, section) {
  const scope = sgAttachScope(ref.route.projectId);
  const {task} = await sgAttachCall(scope, 'tasks_get', {task_id: ref.route.taskId});
  if (!task || String(task.id) !== String(ref.route.taskId)) throw Object.assign(new Error('missing'), {code: 'not_found'});
  section.record = {task, slug: scope.slug || null};
  section.setSubtitle(typeof task.title === 'string' && task.title !== ref.label ? task.title : '');
  const fields = elt('dl', 'sg-attachment-fields');
  const profile = task.customer_profile && typeof task.customer_profile === 'object' ? task.customer_profile : {};
  for (const [label, value] of [['Title', task.title], ['Task type', task.task_type], ['Task state', task.status],
    ['Company', profile.company], ['Contact name', profile.contact_name], ['Email', profile.email],
    ['Phone', profile.phone], ['Website', profile.website]]) {
    const text = sgAttachCell(value).trim();
    if (text) fields.append(elt('dt', '', label), elt('dd', '', text));
  }
  if (typeof task.overview !== 'string' || !task.overview.trim()) return [fields];
  const overview = elt('div', 'sg-report sg-attachment-overview');
  if (typeof chatViewMarkdown === 'function') overview.innerHTML = chatViewMarkdown(task.overview);
  else overview.textContent = task.overview;
  return [fields, overview];
}

async function sgAttachOpen(ref, section) {
  try {
    if (ref.kind === 'file' && typeof agentFilePreviewOpen === 'function'
      && await agentFilePreviewOpen({href: ref.href, title: ref.label})) return;
    if (ref.kind === 'task' && typeof agentOpenRecordReference === 'function') {
      const {task, slug} = section.record || {};
      const projectId = ref.route.projectId !== undefined ? ref.route.projectId : task ? task.project_id ?? null : undefined;
      if (projectId !== undefined && await agentOpenRecordReference({type: 'task', id: ref.route.taskId, project_id: projectId,
        project_slug: slug || undefined, label: task?.title, task_type: task?.task_type, state: task?.status, can_thread: true})) return;
    }
  } catch (_) { /* the viewer page still opens it */ }
  window.open(ref.href, '_blank', 'noopener');
}

// Icons are the chat's fixed markup; nothing from the reference reaches innerHTML.
function sgAttachFace(ref) {
  const icons = typeof CHAT_VIEW_ICONS === 'object' && CHAT_VIEW_ICONS || {};
  if (ref.kind !== 'file') return {icon: icons[ref.kind] || '', kind: SG_ATTACH_KIND[ref.kind]};
  const name = (new URLSearchParams(ref.route.search).get('path') || '').split('/').pop() || ref.label;
  const [glyph, kind] = typeof chatViewFileKind === 'function' ? chatViewFileKind(name) : ['file', 'File'];
  const glyphs = typeof CHAT_VIEW_FILE_ICONS === 'object' && CHAT_VIEW_FILE_ICONS;
  const icon = glyphs ? `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${glyphs[glyph] || glyphs.file}</svg>` : '';
  return {icon, kind};
}
function sgAttachPill(ref) {
  const {icon, kind} = sgAttachFace(ref), pill = elt('button', 'sg-attachment-pill');
  pill.type = 'button';
  pill.dataset.sgAttachment = ref.href;
  pill.dataset.kind = ref.kind;
  pill.setAttribute('aria-label', `Open ${kind}: ${ref.label}`);
  pill.setAttribute('aria-haspopup', 'dialog');
  const art = elt('span', 'sg-attachment-pill-icon');
  art.setAttribute('aria-hidden', 'true');
  art.innerHTML = icon;
  pill.append(art, elt('span', 'sg-attachment-pill-name', ref.label), elt('span', 'sg-attachment-pill-kind', kind));
  pill.title = ref.label;
  pill.onclick = event => { event.stopPropagation(); sgAttachShow(ref, pill, kind); };
  return pill;
}

const SG_ATTACH_SHRINK = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 14h6v6M20 10h-6V4M14 10l7-7M3 21l7-7"/></svg>';
// The body is read once, at creation; `failed` makes the next open build a new cover.
function sgAttachCover(ref, kind) {
  const section = elt('section', 'sg sg-attachment sg-attachment-full');
  section.dataset.sgAttachment = ref.href;
  section.dataset.kind = ref.kind;
  section.tabIndex = -1;
  section.setAttribute('role', 'dialog');
  section.setAttribute('aria-label', `${kind}: ${ref.label}`);
  const head = elt('header', 'sg-attachment-head'), names = elt('div', 'sg-attachment-names');
  const subtitle = elt('small', 'sg-attachment-sub');
  names.append(elt('strong', 'sg-attachment-title', ref.label), elt('span', 'sg-attachment-kind', kind), subtitle);
  const button = (className, label, text) => {
    const node = elt('button', className, text);
    node.type = 'button';
    node.setAttribute('aria-label', label);
    return node;
  };
  const open = button('btn-line btn-sm sg-attachment-open', `Open ${ref.label} in its own viewer`, 'Open');
  const min = button('sg-attachment-min', 'Minimize');
  min.innerHTML = SG_ATTACH_SHRINK;
  min.title = 'Minimize';
  head.append(names, open, min);
  const body = elt('div', 'sg-attachment-body');
  body.append(elt('p', 'sg-notice', 'Loading…'));
  section.append(head, body);
  const control = {section, min, record: null, failed: false,
    setSubtitle: text => { subtitle.textContent = text ? `· ${text}` : ''; },
    setTall: () => body.classList.add('sg-attachment-body-framed'),
    open: () => sgAttachOpen(ref, control)};
  open.onclick = event => { event.stopPropagation(); void control.open(); };
  const [read, what] = ref.kind === 'file' ? [sgAttachFileBody, 'file']
    : ref.kind === 'table' ? [sgAttachTableBody, 'table'] : [sgAttachTaskBody, 'record'];
  Promise.resolve().then(() => read(ref, control)).then(nodes => body.replaceChildren(...nodes), error => {
    control.failed = true;
    body.replaceChildren(elt('p', 'sg-notice sg-attachment-error', sgAttachFailure(error, what)));
  });
  return control;
}

let sgAttachOpenCover = null;
function sgAttachShow(ref, pill, kind) {
  sgAttachOpenCover?.close(false);
  if (!pill._sgCover || pill._sgCover.failed) pill._sgCover = sgAttachCover(ref, kind);
  const {section, min} = pill._sgCover, pane = pill.closest('.agfocus') || pill.closest('.tbody');
  const scrollTop = pane?.scrollTop, scrollLeft = pane?.scrollLeft;
  const onKey = event => {
    if (event.key !== 'Escape') return;
    event.preventDefault();
    event.stopPropagation();
    cover.close(true);
  };
  // a rerendered or closed Signoff takes its pill, and so the cover, away
  const gone = new MutationObserver(() => { if (!pill.isConnected) cover.close(false); });
  const cover = {close(refocus) {
    if (sgAttachOpenCover !== cover) return;
    sgAttachOpenCover = null;
    gone.disconnect();
    section.removeEventListener('keydown', onKey);
    section.remove();
    if (pane?.isConnected) pane.scrollTo(scrollLeft, scrollTop);
    if (refocus && pill.isConnected) pill.focus({preventScroll: true});
  }};
  sgAttachOpenCover = cover;
  min.onclick = event => { event.stopPropagation(); cover.close(true); };
  (pane || document.body).append(section);
  section.addEventListener('keydown', onKey);
  gone.observe(document.body, {childList: true, subtree: true});
  section.focus({preventScroll: true});
}

// Unchanged references keep their pills and whatever they already read.
function sgAttachmentsMount(host, source) {
  if (!host) return;
  const refs = sgAttachmentRefs(source), key = refs.map(ref => ref.href).join('\n');
  if (host._sgAttachKey === key) return;
  sgAttachmentsClear(host);
  host._sgAttachKey = key;
  if (!refs.length) return;
  host.hidden = false;
  const row = elt('div', 'sg-attachment-pills');
  row.append(...refs.map(sgAttachPill));
  host.append(elt('h3', 'sg-attachments-heading', 'Attachments'), row);
}
function sgAttachmentsClear(host) {
  if (!host) return;
  host._sgAttachKey = '';
  host.replaceChildren();
  host.hidden = true;
}

// A plain click on a linked reference acts as its pill; on window capture, so it runs before safe-links stops it.
window.addEventListener('click', event => {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const link = event.target instanceof Element ? event.target.closest('.sg-detail a.safe-link') : null;
  if (!link || link.closest('.sg-attachments')) return;
  const href = link.getAttribute('href');
  const pill = href && [...link.closest('.sg-detail').querySelectorAll('.sg-attachments button.sg-attachment-pill')]
    .find(node => node.dataset.sgAttachment === href);
  if (!pill) return;
  event.preventDefault();
  pill.click();
}, true);
