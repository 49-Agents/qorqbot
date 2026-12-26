// The one Chat presentation: message list, markdown, timestamps, reference chips and previews, scrolling, pending receipts and
// composer. Native Chat (js/global-chat.js), item discussions (js/conversation.js) and Action discussions (js/actions.js) all render
// through mountChatView; docs/SHARED-CHAT-VIEW-CONTRACT.md is its interface.
// Record threads opt into reference rows (options.recordReferences): contiguous related Task/Action entries share one flat
// attachment list and a message's own Task/Action references share the same rows inside that message. Grouping is presentation only.
// Presentation only: this module makes no request, stores no draft, never sorts, never decides who may write and never acknowledges
// anything. Controllers hand it normalized data and receive plain callbacks.
// Times: a clock above the first message of an hour, a day line where the date changes, and the exact time beside Copy.
// A paste longer than this is attached as a text file where the composer takes files.
const LONG_PASTE_CHARS = 4000;
const CHAT_VIEW_TIME = new Intl.DateTimeFormat(undefined, {hour:'2-digit', minute:'2-digit'});
const CHAT_VIEW_FULL_TIME = new Intl.DateTimeFormat(undefined, {dateStyle:'full', timeStyle:'long'});
const CHAT_VIEW_EXACT_TIME = new Intl.DateTimeFormat(undefined, {dateStyle:'medium', timeStyle:'medium'});
function chatViewDayLabel(date, now = new Date()) {
  const yesterday = new Date(now); yesterday.setDate(now.getDate() - 1);
  if (date.toDateString() === now.toDateString()) return 'Today';
  if (date.toDateString() === yesterday.toDateString()) return 'Yesterday';
  return new Intl.DateTimeFormat(undefined, {weekday:'long', month:'long', day:'numeric', ...(date.getFullYear() === now.getFullYear() ? {} : {year:'numeric'})}).format(date);
}
function chatViewTimestamp(date) {
  const full = esc(CHAT_VIEW_FULL_TIME.format(date));
  return `<time class="gchat-time" datetime="${date.toISOString()}" title="${full}" aria-label="${full}">${esc(CHAT_VIEW_TIME.format(date))}</time>`;
}

// ---- Markdown (headings, lists, quotes, tables, code, emphasis, and the shared safe links)
const chatViewInline = text => {
  let html = '';
  text.split(/(`[^`\n]+`)/g).forEach(part => {
    if (part.length > 2 && part[0] === '`' && part.endsWith('`')) { html += `<code>${esc(part.slice(1, -1))}</code>`; return; }
    // Links come from the one shared renderer; emphasis is applied only outside the anchors it produced.
    html += renderSafeLinks(part).split(/(<a class="safe-link"[^>]*>(?:<img [^>]*>|[^<]*)<\/a>)/g).map((piece, index) => index % 2 ? piece : piece
      .replace(/\*\*(?=\S)([^*\n]+?)(?<=\S)\*\*/g, '<strong>$1</strong>')
      .replace(/(^|[^*\w])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![*\w])/g, '$1<em>$2</em>')).join('');
  });
  return html;
};
// Pipe tables use the same single-backtick code spans as the inline renderer. Outer pipes are optional.
function chatViewTableCells(line) {
  const cells = [];
  let cell = '', code = false, lastPipe = false;
  const text = line.trim();
  for (let i = 0; i < text.length; i++) {
    const char = text[i];
    lastPipe = false;
    if (char === '\\' && text[i + 1] === '|') { cell += '|'; i++; continue; }
    if (char === '\\' && text[i + 1] === '\\') { cell += '\\\\'; i++; continue; }
    if (char === '`') code = !code && text.indexOf('`', i + 1) > 0;
    if (char === '|' && !code) { cells.push(cell); cell = ''; lastPipe = true; continue; }
    cell += char;
  }
  cells.push(cell);
  if (text.startsWith('|')) cells.shift();
  if (lastPipe && cells.length) cells.pop();
  return cells.map(item => item.trim());
}
const chatViewTableAlign = cell => {
  const match = /^(:)?-{3,}(:)?$/.exec(cell);
  return match ? (match[1] && match[2] ? 'center' : match[2] ? 'right' : match[1] ? 'left' : '') : null;
};
function chatViewTable(head, align, rows) {
  const cell = (tag, text, i) => `<${tag}${tag === 'th' ? ' scope="col"' : ''}${align[i] ? ` class="gc-${align[i]}"` : ''}>${chatViewInline(text)}</${tag}>`;
  const row = (tag, cells) => `<tr>${align.map((_, i) => cell(tag, cells[i] ?? '', i)).join('')}</tr>`;
  return `<div class="gc-table-wrap" role="region" aria-label="Table" tabindex="0"><table><thead>${row('th', head)}</thead>${rows.length ? `<tbody>${rows.map(cells => row('td', cells)).join('')}</tbody>` : ''}</table></div>`;
}
// List items nest by indentation: an item indented more than the one before opens a list inside it. A bullet and a
// numbered item side by side at one level are two lists.
function chatViewList(items) {
  let html = '';
  const open = [];
  for (const item of items) {
    while (open.length > 1 && item.indent < open.at(-1).indent) html += `</li></${open.pop().tag}>`;
    const top = open.at(-1);
    if (!top || item.indent > top.indent) { html += `<${item.tag}><li>`; open.push({tag: item.tag, indent: item.indent}); }
    else if (top.tag !== item.tag) { html += `</li></${top.tag}><${item.tag}><li>`; open[open.length - 1] = {tag: item.tag, indent: item.indent}; }
    else html += '</li><li>';
    html += chatViewInline(item.text);
  }
  while (open.length) html += `</li></${open.pop().tag}>`;
  return html;
}
function chatViewMarkdown(source) {
  const lines = String(source ?? '').replace(/\r\n?/g, '\n').split('\n');
  const out = [];
  let paragraph = [], list = null, quote = [];
  const flushParagraph = () => { if (paragraph.length) out.push(`<p>${paragraph.map(chatViewInline).join('<br>')}</p>`); paragraph = []; };
  const flushList = () => { if (list) out.push(chatViewList(list.items)); list = null; };
  const flushQuote = () => { if (quote.length) out.push(`<blockquote>${quote.map(chatViewInline).join('<br>')}</blockquote>`); quote = []; };
  const flush = () => { flushParagraph(); flushList(); flushQuote(); };
  for (let index = 0; index < lines.length; index++) {
    const line = lines[index];
    const fence = /^\s*```\s*([\w+-]{0,20})\s*$/.exec(line);
    if (fence) {
      flush();
      const code = [];
      while (++index < lines.length && !/^\s*```\s*$/.test(lines[index])) code.push(lines[index]);
      out.push(`<pre><code>${esc(code.join('\n'))}</code></pre>`);
      continue;
    }
    if (!line.trim()) { flush(); continue; }
    const heading = /^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$/.exec(line);
    if (heading) { flush(); out.push(`<p class="gc-heading">${chatViewInline(heading[2])}</p>`); continue; }
    const bullet = /^(\s*)[-*+]\s+(.+)$/.exec(line), numbered = /^(\s*)\d{1,3}[.)]\s+(.+)$/.exec(line);
    if (bullet || numbered) {
      const match = bullet || numbered;
      flushParagraph(); flushQuote();
      (list ||= {items: []}).items.push({tag: bullet ? 'ul' : 'ol', indent: match[1].replace(/\t/g, '    ').length, text: match[2]});
      continue;
    }
    const quoted = /^\s*>\s?(.*)$/.exec(line);
    if (quoted) { flushParagraph(); flushList(); quote.push(quoted[1]); continue; }
    flushList(); flushQuote();
    if (line.includes('|') && index + 1 < lines.length && lines[index + 1].includes('|')) {
      const head = chatViewTableCells(line), marks = chatViewTableCells(lines[index + 1]).map(chatViewTableAlign);
      if (head.length === marks.length && marks.length && marks.every(mark => mark !== null)) {
        flushParagraph();
        const rows = [];
        index++;
        while (index + 1 < lines.length && lines[index + 1].trim() && lines[index + 1].includes('|') && !/^\s*```/.test(lines[index + 1])) rows.push(chatViewTableCells(lines[++index]));
        out.push(chatViewTable(head, marks, rows));
        continue;
      }
    }
    paragraph.push(line);
  }
  flush();
  return out.join('');
}

function chatViewReferenceTarget(href) {
  const safe = safeLinkUrl(href);
  if (!safe) return null;
  const url = new URL(safe, location.origin);
  const viewer = url.origin === location.origin && ['/files/view', '/tables/view'].includes(url.pathname);
  const path = viewer ? url.searchParams.get('path') || '' : url.pathname;
  const image = /\.(?:png|jpe?g|gif|webp)$/i.test(path);
  const kind = image ? 'Image' : viewer ? url.pathname === '/tables/view' ? 'Table' : 'File' : 'Web page';
  return {url, viewer, image, kind, path};
}

// Pending uploads and saved file references share their file-type classification and glyphs.
// Classification is presentation only; the existing viewer still decides how to open it.
function chatViewFileKind(name) {
  const ext = /\.([a-z0-9]+)$/i.exec(name)?.[1].toLowerCase() || '';
  if (/^(png|jpe?g|gif|webp|svg|avif|heic|bmp|tiff?)$/.test(ext)) return ['image', 'Image'];
  if (ext === 'pdf') return ['pdf', 'PDF'];
  if (/^(csv|tsv|xlsx?|ods)$/.test(ext)) return ['sheet', 'Spreadsheet'];
  if (/^(mp4|mov|webm|m4v|avi|mkv)$/.test(ext)) return ['video', 'Video'];
  if (/^(mp3|wav|m4a|ogg|flac|aac)$/.test(ext)) return ['audio', 'Audio'];
  if (/^(zip|gz|tgz|tar|7z|rar|bz2|xz)$/.test(ext)) return ['archive', 'Archive'];
  if (/^html?$/.test(ext)) return ['code', 'HTML'];
  if (/^(js|jsx|ts|tsx|py|rb|go|rs|java|c|cpp|h|sh|css|jsonl?|ya?ml|toml|xml|sql)$/.test(ext)) return ['code', 'Code'];
  if (/^(md|txt|docx?|odt|rtf|pages)$/.test(ext)) return ['document', ext === 'md' ? 'Markdown' : ext === 'txt' ? 'Text' : 'Document'];
  return ['file', 'File'];
}
const CHAT_VIEW_FILE_ICONS = {
  file: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8zM14 3v5h5M9 13h6M9 17h6"/>',
  image: '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="m21 15-5-5L5 21"/>',
  sheet: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 10h18M3 15h18M9 4v16"/>',
  code: '<path d="m8 7-5 5 5 5m8-10 5 5-5 5m-3-13-2 16"/>',
  video: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="m10 8 6 4-6 4z"/>',
  audio: '<path d="M9 18V5l12-2v13M9 9l12-2"/><ellipse cx="6" cy="18" rx="3" ry="3"/><ellipse cx="18" cy="16" rx="3" ry="3"/>',
  archive: '<rect x="3" y="3" width="18" height="4" rx="1"/><path d="M5 7v13h14V7M10 11h4M12 7v4"/>',
};
function chatViewFileFace(name, kind) {
  return `<span class="gchat-file-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">${CHAT_VIEW_FILE_ICONS[kind[0]] || CHAT_VIEW_FILE_ICONS.file}</svg></span><span class="gchat-file-label"><span class="gchat-file-name">${esc(name)}</span><small>${kind[1]}</small></span>`;
}

// Rendered files and websites use the same flat rows as Task/Action references.
// A row never requests anything until clicked: websites open a new tab, files use the preview.
function chatViewLinkRow(target, label, glyph, metadata, {newTab=false}={}) {
  const row = document.createElement(newTab ? 'a' : 'button');
  row.className = 'gchat-ref-row';
  if (newTab) {
    row.href = target.url.href; row.target = '_blank'; row.rel = 'noopener noreferrer';
    row.setAttribute('aria-label', `Open ${label} in a new tab`);
  } else {
    row.type = 'button'; row.dataset.previewHref = target.url.href; row.dataset.previewTitle = label;
    row.setAttribute('aria-label', `Preview ${label}`);
  }
  if (glyph) {
    const icon = document.createElement('span'); icon.className = 'gchat-ref-row-icon';
    icon.setAttribute('aria-hidden', 'true'); icon.innerHTML = glyph;
    row.append(icon);
  }
  const title = document.createElement('span'); title.className = 'gchat-ref-row-title'; title.textContent = label;
  row.append(title);
  const meta = document.createElement('span'); meta.className = 'gchat-ref-row-meta';
  meta.textContent = metadata; row.append(meta);
  return row;
}
function chatViewWebsiteRow(target, label) {
  const row = chatViewLinkRow(target, label, '', target.url.hostname, {newTab:true});
  row.lastElementChild.classList.add('gchat-ref-row-host');
  return row;
}
function chatViewFileRow(target, label) {
  const kind = chatViewFileKind(target.path);
  const glyph = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">${CHAT_VIEW_FILE_ICONS[kind[0]] || CHAT_VIEW_FILE_ICONS.file}</svg>`;
  const row = chatViewLinkRow(target, label, glyph, kind[1]);
  row.classList.add('gchat-file-reference'); row.dataset.fileKind = kind[0];
  return row;
}
// Chips represent rendered links, never code samples. No document/image request happens until a chip is opened.
function chatViewReferenceChips(body, {includeExternalLinks = true} = {}) {
  const chips = document.createElement('div'), seen = new Set();
  chips.className = 'gchat-references';
  let run = null;
  for (const link of body.querySelectorAll('a.safe-link')) {
    if (link.classList.contains('safe-image-link')) continue; // already shown inline
    if (link.dataset.tableReference !== undefined) continue; // already a table reference
    const target = chatViewReferenceTarget(link.href);
    if (!target || (!includeExternalLinks && !target.viewer) || seen.has(target.url.href)) continue;
    seen.add(target.url.href);
    const website = !target.viewer && !target.image;
    const file = target.image || target.viewer && target.url.pathname === '/files/view';
    if (website || file) {
      if (!run) {
        run = document.createElement('div');
        run.className = 'gchat-ref-group gchat-ref-group-inline';
        run.setAttribute('role', 'group'); run.setAttribute('aria-label', 'File and website references');
        const rows = document.createElement('div'); rows.className = 'gchat-ref-rows';
        run.append(rows); chips.append(run);
      }
      run.firstElementChild.append(file ? chatViewFileRow(target, link.textContent) : chatViewWebsiteRow(target, link.textContent));
      continue;
    }
    run = null;
    const chip = document.createElement('button');
    chip.type = 'button'; chip.className = 'gchat-reference';
    chip.dataset.previewHref = target.url.href; chip.dataset.previewTitle = link.textContent;
    chip.setAttribute('aria-label', `Preview ${link.textContent}`);
    const label = document.createElement('span'); label.textContent = link.textContent;
    const kind = document.createElement('small'); kind.textContent = target.kind;
    chip.append(label, kind);
    chips.append(chip);
  }
  return chips.childElementCount ? chips : null;
}

// Promote validated same-origin table viewer links into canonical table references, which show the table's own name. A link that
// is part of a sentence also stays in it, so the sentence keeps its words; one that stands alone is only the reference.
function chatViewExtractTableLinks(body) {
  const refs = [], links = [], seen = new Set();
  for (const link of body.querySelectorAll('a.safe-link')) {
    let url;
    try { url = new URL(link.href, location.origin); } catch (_) { continue; }
    if (url.origin !== location.origin || url.pathname !== '/tables/view' || url.hash) continue;
    const route = tableViewRoute(url.search);
    if (!route) continue;
    const value = {type: 'table', id: route.tableId, ...(route.projectId === undefined ? {} : {project_id: route.projectId})};
    const key = chatViewReferenceKey(value);
    links.push(link);
    if (seen.has(key)) continue;
    seen.add(key);
    refs.push({key: `table-link:${key}`, label: link.textContent.trim(), value});
  }
  for (const link of links) link.dataset.tableReference = '';
  const inSentence = link => {
    const block = (link.closest('p, li, td, th, h1, h2, h3, h4, h5, h6, blockquote, .gc-heading, .gchat-text') || body).cloneNode(true);
    for (const own of block.querySelectorAll('[data-table-reference]')) own.remove();
    return /[\p{L}\p{N}]/u.test(block.textContent);
  };
  const alone = links.filter(link => !inSentence(link));
  for (const link of alone) link.remove();
  body.normalize();
  return refs;
}

function chatViewOwnerReferences(body) {
  const chips = chatViewReferenceChips(body, {includeExternalLinks: false});
  let removed = false;
  // A copied attachment is shown once as its reference card. Its local path
  // stays in the native transcript, rather than cluttering the visible text.
  for (const link of body.querySelectorAll('a.safe-link')) {
    const target = chatViewReferenceTarget(link.href), path = target?.url.searchParams.get('path') || '';
    if (target?.viewer && /(?:^|\/)agents\/[^/]+\/downloads\//.test(path)) { link.remove(); removed = true; }
  }
  if (removed) {
    const text = body.querySelector('.gchat-text');
    text?.normalize();
    if (text?.lastChild?.nodeType === Node.TEXT_NODE) text.lastChild.textContent = text.lastChild.textContent.trimEnd();
    if (!body.textContent.trim()) body.hidden = true;
  }
  return chips;
}

// ---- typed references (Ordubashy request_user_input): resolved, identity-only DTOs drawn under their message.
// A browser is a real iframe whose node survives every repaint of its message; a Signoff is mounted by the controller through
// options.mountSignoff(ref, host) and returns its disposer. The view never decides, fetches or trusts a model-supplied URL.
const CHAT_VIEW_ICONS = {
  browser: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18"/></svg>',
  table: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18M9 9v11m6-11v11"/></svg>',
  task: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="4" width="16" height="17" rx="2"/><path d="M9 4.5V3h6v1.5M8 10h8m-8 4h8m-8 4h5"/></svg>',
  // The existing Project icon marks a typed Project reference; it is informational, like a Task chip.
  project: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="7" width="18" height="14" rx="2"/><path d="M8 7V5a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2M3 12a24 24 0 0 0 18 0M10 13h4"/></svg>',
};
const CHAT_VIEW_TASK_STATES = {open: 'Open', working: 'Working', waiting: 'Waiting', done: 'Done', cancelled: 'Cancelled'};
// A related Action has no execution state of its own, but the existing Action reader does call a withdrawn one
// "Withdrawn"; only a supplied, known state is labelled. Anything else stays its honest raw value or is omitted.
const CHAT_VIEW_REFERENCE_STATES = {...CHAT_VIEW_TASK_STATES, withdrawn: 'Withdrawn'};
// Record threads draw a related Task/Action as one flat attachment row. The glyph is the existing activity/heartbeat icon
// (T_VIEW_ICON.activity), kept local so the shared view never depends on tasks.js having loaded first.
const CHAT_VIEW_ACTIVITY_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 12h-2.48a2 2 0 0 0-1.93 1.46l-2.35 8.36a.25.25 0 0 1-.48 0L9.24 2.18a.25.25 0 0 0-.48 0l-2.35 8.36A2 2 0 0 1 4.49 12H2"/></svg>';
const chatViewStateText = state => !state ? '' : (CHAT_VIEW_REFERENCE_STATES[state] || String(state));
const chatViewStateClass = state => state && Object.hasOwn(CHAT_VIEW_TASK_STATES, state) ? ` ${state}` : '';
// Ordinary message references expose their opaque value; only an authorized Task/Action becomes a flat row.
const chatViewReferenceKind = ref => ref?.value?.type === 'task' || ref?.value?.type === 'action' ? ref.value.type : '';
const chatViewTypedKey = ref => `${ref.type}:${ref.project_id || ''}:${ref.id}`;
// Same rule as the Focus browser frame: an absolute http(s) URL without credentials; anything else is unavailable.
function chatViewViewerUrl(value) {
  try {
    if (!value || /\s/.test(value)) return '';
    const url = new URL(value);
    return ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password ? url.href : '';
  } catch (_) { return ''; }
}
const chatViewDimension = value => Number.isSafeInteger(value) && value > 0 && value <= 32768 ? value : null;
const chatViewReferenceKey = ref => {
  let scope = 'unresolved';
  if (Object.hasOwn(ref || {}, 'project_id') && ref.project_id === null) scope = ref.project_slug ? `global:invalid:${ref.project_slug}` : 'global';
  else if (ref?.project_id != null) {
    const projects = typeof state !== 'undefined' ? state.projects || [] : [];
    const project = projects.find(item => item.id === ref.project_id || item.project_id === ref.project_id);
    scope = project?.slug && (!ref.project_slug || ref.project_slug === project.slug) ? `project:${ref.project_id}` : `project:${ref.project_id}:invalid:${ref.project_slug || ''}`;
  } else if (ref?.project_slug) scope = `slug:${ref.project_slug}`;
  return JSON.stringify([ref?.type || '', scope, ref?.id ?? null]);
};
const chatViewReferenceScope = ref => {
  // A table link with its id alone is read from the root route, which finds the table's project from its id.
  if (!Object.hasOwn(ref || {}, 'project_id')) return ref?.type === 'table' && ref.id && !ref.project_slug ? {key: 'located', path: '/root'} : null;
  if (ref.project_id === null) return ref.project_slug ? null : {key: 'global', path: '/root'};
  if (typeof ref.project_id !== 'string' || !ref.project_id) return null;
  const project = (typeof state !== 'undefined' ? state.projects || [] : []).find(item => item.id === ref.project_id || item.project_id === ref.project_id);
  if (!project?.slug || (ref.project_slug && ref.project_slug !== project.slug)) return null;
  return {key: ref.project_id, path: `/project/${encodeURIComponent(project.slug)}`};
};
const chatViewReferenceFailureIsDenied = error => [401, 403, 404].includes(error?.httpStatus) || /^(forbidden|not_found|policy_denied|invalid_principal|operation_unavailable|unavailable)$/i.test(String(error?.code || ''));
function chatViewReferenceRuntime() {
  const reads = new Map(), queue = []; let active = 0, disposed = false;
  const pump = () => { while (!disposed && active < 4 && queue.length) {
    const item = queue.shift(); active++;
    Promise.resolve().then(async () => {
      const scope = chatViewReferenceScope(item.ref);
      if (!scope) { item.result = {unresolved: true}; return; }
      const raw = await post(`${scope.path}/operations/${item.ref.type === 'table' ? 'tables_get' : 'tasks_get'}`,
        item.ref.type === 'table' ? {table_id: item.ref.id, ...(scope.key === 'global' ? {scope: 'global'} : {})} : {task_id: item.ref.id});
      const data = coreData(raw), value = item.ref.type === 'table' ? data?.table : data?.task;
      // A table link may name its table by the short id; the answer carries the full one.
      const short = item.ref.type === 'table' && SAFE_LINK_SHORT_ID.test(item.ref.id);
      if (!value || (!short && String(value.id) !== String(item.ref.id))) throw Object.assign(new Error('Reference unavailable.'), {code: 'not_found'});
      item.result = {data: value};
    }).catch(error => { item.result = chatViewReferenceFailureIsDenied(error) ? {denied: true} : {error: true}; }).finally(() => {
      active--; if (reads.get(item.key) === item) { item.status = 'settled'; for (const [el, update] of item.subscribers) if (el.isConnected) update(item.result); item.subscribers.clear(); } pump();
    });
  }};
  return {
    read(ref, element, update) {
      if (!ref || !['table', 'task'].includes(ref.type) || !ref.id || ref.unavailable || ref.available === false) return null;
      const key = chatViewReferenceKey(ref); let item = reads.get(key);
      if (!item) { item = {key, ref, status:'queued', subscribers:new Map(), result:null}; reads.set(key,item); queue.push(item); pump(); }
      if (item.status === 'settled') { if (element?.isConnected) update(item.result); return item.result; }
      if (element) item.subscribers.set(element,update); return null;
    },
    // The full id and project (null is Global) that a settled read of a table named by its id alone reported, or null before it settles.
    located(ref) {
      const item = reads.get(chatViewReferenceKey(ref)), data = item?.status === 'settled' ? item.result?.data : null;
      return data && Object.hasOwn(data, 'project_id') ? {id: data.id, project_id: data.project_id ?? null} : null;
    },
    retain(keys) { const keep = new Set(keys); for (const [key,item] of reads) if (!keep.has(key)) { reads.delete(key); item.subscribers.clear(); }
      for (let i=queue.length-1;i>=0;i--) if (reads.get(queue[i].key)!==queue[i]) queue.splice(i,1); },
    dispose() { disposed=true; queue.length=0; reads.clear(); },
  };
}
function chatViewPaintReference(button, ref, result, onOpen) {
  const denied = ref.unavailable || ref.available === false || result?.denied || result?.unresolved;
  const data = result?.data, isTable = ref.type === 'table';
  const label = denied ? 'Unavailable reference' : (data?.title || ref.label || (isTable ? 'Table' : 'Record'));
  // References are compact navigation, not miniature profiles. Keep the saved description untouched.
  const description = !denied && isTable ? String(data?.description ?? ref.description ?? '').trim() : '';
  const words = description ? description.split(/\s+/) : [];
  const detail = words.slice(0, 5).join(' ') + (words.length > 5 ? '…' : '');
  button.replaceChildren(); button.className = `gchat-reference gchat-reference-block gchat-${ref.type}-reference${denied ? ' gchat-reference-unavailable' : ''}`;
  button.disabled = !!denied || typeof onOpen !== 'function';
  const icon = document.createElement('span'); icon.className='gchat-reference-icon'; icon.setAttribute('aria-hidden','true'); icon.innerHTML=CHAT_VIEW_ICONS[ref.type] || '';
  if (ref.type === 'task' && typeof taskTypeIcon === 'function') icon.innerHTML=taskTypeIcon(data?.task_type || ref.task_type) || icon.innerHTML;
  button.append(icon);
  const content=document.createElement('span'); content.className='gchat-reference-content';
  const title=document.createElement('span'); title.className='gchat-reference-title'; title.textContent=label; content.append(title);
  if(detail){const small=document.createElement('span');small.className='gchat-reference-detail';small.textContent=detail;content.append(small);}
  button.append(content);
}
// Fit a display of the given size inside the box without cropping or distortion (as the Focus desktop frame does).
function chatViewFit(width, height, displayWidth, displayHeight) {
  if (!displayWidth || !displayHeight) return {width, height};
  const scale = Math.min(width / displayWidth, height / displayHeight);
  return {width: displayWidth * scale, height: displayHeight * scale};
}
const chatViewTypedRoute = ref => JSON.stringify([ref.type, ref.project_id || null, ref.project_slug || null, ref.type === 'browser' ? ref.viewer_url : null]);
const chatViewTypedSignature = ref => JSON.stringify([ref.type, ref.project_id || null, ref.id, ref.available !== false, ref.label, ref.state, ref.viewer_url, ref.project_slug || null, ref.width, ref.height, ref.role, ref.presentation, ref.agent_id, ref.tab_id, ref.agent_label, ref.type === 'task' || ref.type === 'table' ? ref : null]);
function chatViewTypedChip(ref, cls) {
  const chip = document.createElement('span');
  chip.className = `gchat-reference ${cls}`;
  if (ref.type === 'project' && ref.available !== false) {
    const icon = document.createElement('span'); icon.className = 'gchat-project-icon'; icon.setAttribute('aria-hidden', 'true');
    icon.innerHTML = CHAT_VIEW_ICONS.project;
    chip.append(icon);
  }
  if (ref.type === 'task' && ref.available !== false) {
    const dot = document.createElement('span');
    dot.className = 'ball agfocus-task-state gchat-task-state' + (Object.hasOwn(CHAT_VIEW_TASK_STATES, ref.state) ? ' ' + ref.state : '');
    dot.setAttribute('aria-hidden', 'true');
    dot.append(Object.assign(document.createElement('span'), {className: 'core'}));
    chip.append(dot);
  }
  const label = document.createElement('span'); label.textContent = ref.label || '';
  chip.append(label);
  // The status ball already shows the state; keep its word only as clipped text for the accessible name, never as a visible label.
  if (ref.type === 'task' && ref.available !== false && ref.state) {
    const state = document.createElement('small'); state.className = 'gchat-reference-state-hidden';
    state.textContent = CHAT_VIEW_TASK_STATES[ref.state] || String(ref.state); chip.append(state);
  }
  return chip;
}
// One browser card: header (name, expand) over the exact configured viewer. Expanding only changes classes, so the same iframe lives on.
function chatViewBrowserCard(ref, url) {
  const slot = document.createElement('div');
  slot.className = 'gchat-browser-slot';
  slot.innerHTML = `<section class="gchat-browser"><header>${CHAT_VIEW_ICONS.browser}<span class="gchat-browser-name"></span>
    <button type="button" class="quiet gchat-browser-expand" aria-label="Expand browser" aria-expanded="false">↗</button></header>
    <div class="gchat-browser-page"></div></section>`;
  const card = slot.firstElementChild, name = card.querySelector('.gchat-browser-name'), button = card.querySelector('button');
  const frame = document.createElement('iframe');
  frame.className = 'gchat-browser-frame';
  frame.referrerPolicy = 'no-referrer';
  frame.setAttribute('allow', 'clipboard-read; clipboard-write; fullscreen');
  frame.src = url;
  const page = card.querySelector('.gchat-browser-page');
  page.append(frame);
  let display = null, observer = null;
  const fit = () => {
    if (!display) { frame.style.width = frame.style.height = ''; return; }
    const box = page.getBoundingClientRect(), size = chatViewFit(box.width, box.height, display.width, display.height);
    frame.style.width = `${Math.floor(size.width)}px`; frame.style.height = `${Math.floor(size.height)}px`;
  };
  const setDisplay = next => {
    const width = chatViewDimension(next.width), height = chatViewDimension(next.height);
    display = width && height ? {width, height} : null;
    page.classList.toggle('is-fitted', !!display); fit();
  };
  if (typeof ResizeObserver === 'function') { observer = new ResizeObserver(fit); observer.observe(page); }
  setDisplay(ref);
  const setLabel = text => { name.textContent = text || 'Browser'; frame.setAttribute('aria-label', `${text || 'Browser'} browser`); card.setAttribute('aria-label', `${text || 'Browser'} browser`); };
  setLabel(ref.label);
  const toggle = open => {
    if (card.classList.contains('is-expanded') === open) return;
    if (open) slot.style.height = `${slot.offsetHeight}px`; else slot.style.height = '';
    card.classList.toggle('is-expanded', open);
    button.textContent = open ? '×' : '↗';
    button.setAttribute('aria-label', open ? 'Close browser' : 'Expand browser');
    button.setAttribute('aria-expanded', String(open));
    if (open) card.setAttribute('role', 'dialog'); else card.removeAttribute('role');
    button.focus({preventScroll: true});
  };
  const onClick = () => toggle(!card.classList.contains('is-expanded'));
  const onKey = event => { if (event.key === 'Escape' && card.classList.contains('is-expanded')) { event.preventDefault(); event.stopPropagation(); toggle(false); } };
  button.addEventListener('click', onClick); card.addEventListener('keydown', onKey);
  // A card is spared from becoming a chip while it is expanded or holds focus (see paintTyped).
  const holds = () => card.classList.contains('is-expanded') || card.contains(document.activeElement);
  return {el: slot, live: true, holds, update: next => { setLabel(next.label); setDisplay(next); return true; }, dispose() {
    observer?.disconnect();
    button.removeEventListener('click', onClick); card.removeEventListener('keydown', onKey);
    frame.src = 'about:blank'; frame.remove(); slot.remove();
  }};
}

// A browser reference outside the last CHAT_VIEW_LIVE_BROWSERS rows: one line, no iframe, no connection. Clicking it asks for the live card in its place.
const CHAT_VIEW_LIVE_BROWSERS = 10;
function chatViewBrowserChip(ref, onOpen) {
  const button = document.createElement('button');
  button.type = 'button'; button.className = 'gchat-reference gchat-tab-reference gchat-browser-chip';
  const paint = next => {
    const title = String(next.label ?? '').trim() || 'Browser';
    button.title = title; button.setAttribute('aria-label', `Open ${title} browser`);
    const icon = document.createElement('span'); icon.className = 'gchat-tab-icon'; icon.setAttribute('aria-hidden', 'true'); icon.innerHTML = CHAT_VIEW_ICONS.browser;
    const name = document.createElement('span'); name.className = 'gchat-tab-title'; name.textContent = title;
    button.replaceChildren(icon, name);
  };
  paint(ref);
  button.onclick = () => onOpen?.();
  return {el: button, live: false, update(next) { paint(next); return true; }, dispose() { button.onclick = null; button.remove(); }};
}

// Tab: one tab of an agent's own browser, as a button. Its label is the page's own title, which is untrusted, so it is only ever set as
// text; nothing in the reference is followed. The click asks the dashboard to show its own live view of this (agent, tab), and does
// nothing where the dashboard cannot (no entry point, agent not shown here). The entry point reports its own failures.
const chatViewTabTarget = ref => typeof ref?.agent_id === 'string' && typeof ref.tab_id === 'string'
  && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(ref.agent_id) && /^[0-9A-F]{32}$/.test(ref.tab_id)
  ? {agentId: ref.agent_id, tabId: ref.tab_id} : null;
function chatViewTabButton(ref) {
  const button = document.createElement('button');
  button.type = 'button';
  let target = null;
  const paint = next => {
    target = chatViewTabTarget(next);
    const title = String(next.label ?? '').trim() || 'Untitled page', agent = String(next.agent_label ?? '').trim();
    button.className = 'gchat-reference gchat-tab-reference';
    button.title = agent ? `${title} — ${agent}` : title;
    button.setAttribute('aria-label', `Open tab: ${button.title}`);
    const icon = document.createElement('span'); icon.className = 'gchat-tab-icon'; icon.setAttribute('aria-hidden', 'true'); icon.innerHTML = CHAT_VIEW_ICONS.browser;
    const name = document.createElement('span'); name.className = 'gchat-tab-title'; name.textContent = title;
    button.replaceChildren(icon, name);
    if (agent) { const owner = document.createElement('span'); owner.className = 'gchat-tab-agent'; owner.textContent = agent; button.append(owner); }
  };
  button.onclick = () => { if (target) Promise.resolve(window.agentBrowserOpenTab?.(target.agentId, target.tabId)).catch(() => {}); };
  paint(ref);
  // A change of availability or of the ids is not an in-place update: the caller replaces the item (and so shows the placeholder).
  return {el: button, update(next) { if (next.available === false || !chatViewTabTarget(next)) return false; paint(next); return true; },
    dispose() { button.onclick = null; button.remove(); }};
}

function chatViewTypedMount(ref, host, options, entryKey) {
  const unavailable = () => {
    const item = {el: chatViewTypedChip({...ref, label: 'Unavailable reference'}, 'gchat-reference-unavailable'), dispose() { item.el.remove(); }};
    item.update = next => next.available === false && (item.el.replaceChildren(...chatViewTypedChip({...next, label: 'Unavailable reference'}, 'gchat-reference-unavailable').childNodes), true);
    return item;
  };
  if (ref.available === false || ref.unavailable) return unavailable();
  if (ref.type === 'table' || ref.type === 'task' || ref.type === 'project') {
    let current=ref;
    const opener=ref.type === 'task' ? (options.onTask === undefined ? options.onReference : options.onTask) : options.onReference;
    const button=document.createElement(typeof opener === 'function' ? 'button' : 'span');
    if(button.tagName==='BUTTON') { button.type='button'; button.onclick=()=>options.openRef(opener,current,entryKey); }
    const paint=(result,requestedKey=chatViewReferenceKey(current))=>{if(chatViewReferenceKey(current)!==requestedKey)return;chatViewPaintReference(button,current,result,opener);};
    const update=next=>{current=next;const requestedKey=chatViewReferenceKey(next);const notify=result=>paint(result,requestedKey);
      paint(options.referenceRuntime.read(next,button,notify),requestedKey);
    };
    update(ref);
    return {el:button,update(next){update(next);return true;},dispose(){button.remove();}};
  }
  if (ref.type === 'delta') {
    const el = document.createElement('button'); el.type = 'button'; el.className = 'gchat-reference';
    el.textContent = ref.label || 'Change'; el.onclick = () => window.overseerOpenDelta?.(ref.id);
    return {el, update(next) { el.textContent = next.label || 'Change'; return true; }, dispose() { el.remove(); }};
  }
  if (ref.type === 'browser') {
    const url = chatViewViewerUrl(ref.viewer_url);
    if (!url) return unavailable();
    return options.browserLive === false ? chatViewBrowserChip(ref, options.onBrowserOpen) : chatViewBrowserCard(ref, url);
  }
  if (ref.type === 'tab') return chatViewTabTarget(ref) ? chatViewTabButton(ref) : unavailable();
  if (ref.type === 'signoff' && options.mountSignoff) {
    const el = document.createElement('div');
    el.className = 'gchat-signoff-reference';
    host.append(el);
    const mounted = options.mountSignoff(ref, el);
    if (!mounted) { el.remove(); return unavailable(); }
    return {el, update: () => true, dispose() { try { mounted?.dispose ? mounted.dispose() : mounted?.(); } finally { el.remove(); } }};
  }
  return unavailable();
}

// ---- recalling a sent message
// ArrowUp in an empty composer brings back what the owner last sent in this conversation, the way a shell does. The history is
// read from the rows the view already shows, so every chat and thread recalls only its own messages and nothing is stored.
// Only the owner's own typed messages count: nudges, session recoveries and other system notes are `notice` rows, a relayed
// Telegram message carries `collapsedSource`, and a note an agent recorded for the owner carries `recorder: 'agent'`.
const chatInputRecallModel = {
  // Oldest first. Immediate repeats are one step.
  history(entries = [], pending = []) {
    const out = [];
    for (const row of [...(entries || []), ...(pending || [])]) {
      if (!row || row.speaker !== 'user' || row.collapsedSource || row.recorder === 'agent' || row.referenceOnly || row.partial === true) continue;
      const text = String(row.text ?? '');
      if (!text.trim()) continue;
      if (out[out.length - 1] !== text) out.push(text);
    }
    return out;
  },
  // state: null, or {index, text} of the recalled message now in the composer. Returns null when the key keeps its ordinary
  // meaning, otherwise {text, state}. An edited recall no longer matches its state, so the arrows are cursor keys again.
  step(state, key, value, history = []) {
    const draft = String(value ?? '');
    const recalled = !!state && draft === state.text;
    if (key !== 'ArrowUp' && key !== 'ArrowDown') return null;
    if (!recalled && (draft !== '' || key === 'ArrowDown')) return null;
    // Messages can arrive or load between two presses: find the recalled one again instead of trusting its old place.
    let at = history.length;
    if (recalled) { at = history[state.index] === state.text ? state.index : history.lastIndexOf(state.text); if (at < 0) at = history.length; }
    const next = at + (key === 'ArrowUp' ? -1 : 1);
    if (next < 0) return recalled ? {text: draft, state} : null;
    if (next >= history.length) return {text: '', state: null};
    return {text: history[next], state: {index: next, text: history[next]}};
  },
};

// ---- the view
// host: element that receives the shared root. render() patches presentation fields; see the contract for their shapes.
function mountChatView(host, options = {}) {
  const defaults = {
    log: options.logLabel || 'Conversation', composer: options.composerLabel || 'Message', placeholder: options.placeholder || 'Message…',
    maxLength: options.maxLength || 20000, older: options.olderLabel || 'Load older messages',
  };
  const model = {
    entries: [], pending: [],
    composer: {hidden: false, inputDisabled: false, sendDisabled: false, sendLabel: 'Send', placeholder: defaults.placeholder, ariaLabel: defaults.composer, maxLength: defaults.maxLength},
    older: {visible: false, disabled: false, label: defaults.older},
    banner: {text: '', role: 'status'},
    empty: {text: '', action: null},
  };
  const nodes = new Map();                       // entry key -> element
  const pendingNodes = new Map();                // pending key -> element
  // Record-thread rows: each contiguous related Task/Action run has one flat attachment container.
  // Identity is source + first record key; nothing about a run is stored or sent anywhere.
  const referenceRows = options.recordReferences === true;
  const groupNodes = new Map();                  // group key -> {el, rows}
  const cleanups = [];
  // olderOnScroll: the reader asks for older messages by moving up at the top; the button is never shown. Nothing loads on mount, render or resize.
  const olderOnScroll = options.olderOnScroll === true, OLDER_EDGE = 80, OLDER_DRAG = 24;
  let lastTop = 0;     // scrollTop at the last scroll event or programmatic move: a prepend restores the anchor downward and must not read as "up"
  // The message line shows the newer of two lines: what the controller says (`model.banner`) and what the view itself has to say
  // (`ownLine`: a failed copy, a link that did not open, the microphone). Closing the one on show brings back the other.
  const BRIEF_MS = 6000, BRIEF_ERROR_MS = 9000;
  let ownLine = null, ownFirst = false, closedText = '', lineShown = null, lineTimer = 0;
  cleanups.push(() => clearTimeout(lineTimer));
  const copyTimers = new Set();
  cleanups.push(() => { copyTimers.forEach(clearTimeout); copyTimers.clear(); });
  let disposed = false, ready = false, initial = true, atBottom = true, unseen = 0, deferBottom = false, pendingState = null;
  const referenceRuntime = chatViewReferenceRuntime();
  let lastState = {top: 0, atBottom: true, anchorKey: null, anchorOffset: 0};

  const root = document.createElement('div');
  root.className = 'chat-view';
  root.innerHTML = `<div class="gchat-banner" role="status" hidden></div>
    <div class="chat-view-feed"><div class="gchat-scroll" tabindex="-1"><button type="button" class="quiet gchat-older" hidden></button>
      <div class="gchat-log" role="log" aria-live="polite" aria-label="${esc(defaults.log)}"></div>
      <div class="gchat-pending-list"></div>
      <div class="gchat-empty" hidden></div></div>
      <button type="button" class="gchat-jump" hidden>New messages ↓</button>
      <section class="gchat-preview-window" role="dialog" aria-label="Document preview" hidden>
        <header><span class="gchat-preview-title"></span><a class="gchat-preview-open" target="_blank" rel="noopener noreferrer" aria-label="Open preview in new tab">↗</a><button type="button" class="quiet" data-preview-close aria-label="Close preview">×</button></header>
        <div class="gchat-preview-content"></div>
      </section></div>`;
  const form = document.createElement('form');
  form.className = 'gchat-composer';
  form.innerHTML = '<textarea rows="1" autocomplete="off"></textarea><button type="submit" class="gchat-send">Send</button>';
  const attachments = document.createElement('div');
  attachments.className = 'gchat-attachments'; attachments.hidden = true;
  form.prepend(attachments);
  let picker = null, attach = null;
  if (options.onFiles) {
    attach = document.createElement('button'); attach.type = 'button'; attach.className = 'gchat-attach quiet';
    attach.setAttribute('aria-label', 'Attach files'); attach.title = 'Attach files';
    attach.innerHTML = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 13a5 5 0 0 0 7 .1l3-3a5 5 0 0 0-7-7l-1.7 1.7M14 11a5 5 0 0 0-7-.1l-3 3a5 5 0 0 0 7 7l1.7-1.7"/></svg>';
    picker = document.createElement('input'); picker.type = 'file'; picker.multiple = true; picker.hidden = true;
    form.insertBefore(attach, form.querySelector('.gchat-send')); form.append(picker);
  }
  const $q = selector => root.querySelector(selector);
  const banner = $q('.gchat-banner'), scroller = $q('.gchat-scroll'), log = $q('.gchat-log'), pendingHost = $q('.gchat-pending-list'), emptyNote = $q('.gchat-empty');
  const olderButton = $q('.gchat-older'), jump = $q('.gchat-jump'), preview = $q('.gchat-preview-window'), previewContent = $q('.gchat-preview-content');
  const input = form.querySelector('textarea'), send = form.querySelector('.gchat-send');
  // Voice input (js/voice-input.js) adds its microphone beside Send when the OpenRouter extension is part of this Qorqbot.
  const mic = options.voiceInput !== false && typeof voiceInput !== 'undefined'
    ? voiceInput.attach({form, input, before: send, maxLength: defaults.maxLength, onChange: () => { if (ready) { paintSend(); tuck(); } }, say: sayLine}) : null;
  host.append(root);
  if (options.composerHost) options.composerHost.append(form);
  else { if (options.footer) root.append(options.footer); root.append(form); }
  if (options.composerHost && options.footer) form.before(options.footer);
  // A collapsed inline composer keeps the one shared banner beside its form so a failed send stays visible.
  if (options.bannerHost) options.bannerHost.append(banner);

  const listen = (target, type, handler, opts) => { target.addEventListener(type, handler, opts); cleanups.push(() => target.removeEventListener(type, handler, opts)); };
  const emit = (name, ...args) => { if (!disposed && ready) options[name]?.(...args); };
  if (mic) cleanups.push(() => mic.dispose());

  // On a device with a mouse the text line is tucked away until the pointer is over the chat (its feed or its composer).
  // It stays out while the line has focus or the microphone is recording or turning words into text. Pointing at the chat
  // also puts the caret in the line (see hoverFocus below).
  const hoverDevice = typeof matchMedia === 'function' && matchMedia('(hover: hover) and (pointer: fine)').matches;
  let pointerOver = false;
  function tuck() {
    if (disposed) return;
    const open = !hoverDevice || pointerOver || form.contains(document.activeElement) || !!mic?.busy;
    if (form.classList.contains('gchat-composer-tucked') !== open) return;
    // With reduced motion the feed changes its height with the line in one step. A scroll event in the same moment would see the new
    // distance and count as leaving the end, so a reader at the end is kept there at once. A reader who had scrolled up is not at the
    // end, even where the folded line leaves less than the limit below; `lastTop` tells a move down that has no scroll event yet.
    const height = scroller.clientHeight, end = shown() && nearBottom() && (atBottom || scroller.scrollTop > lastTop);
    form.classList.toggle('gchat-composer-tucked', !open);
    if (open) resizeComposer();
    if (end && scroller.clientHeight !== height) { scroller.scrollTop = scroller.scrollHeight; lastTop = scroller.scrollTop; }
  }
  if (hoverDevice) {
    // Entering either part, or leaving one for the other, keeps the line out; leaving both (or the window) tucks it.
    const inside = node => node instanceof Node && (host.contains(node) || form.contains(node));
    // Pointing at the chat puts the caret in its input, so typing can start at once. It never takes the caret from another
    // text field or editor, or from a text selection. A caret the pointer put there, with nothing typed, leaves with the pointer.
    let hoverFocused = false;
    const typingElsewhere = () => {
      const active = document.activeElement;
      if (active && active !== document.body && active !== input && (active.isContentEditable || active.matches?.('input, textarea, select'))) return true;
      const selection = typeof getSelection === 'function' ? getSelection() : null;
      return !!selection && !selection.isCollapsed && String(selection).trim() !== '';
    };
    const hoverFocus = () => {
      if (disposed || form.hidden || input.disabled || document.activeElement === input || typingElsewhere()) return;
      input.focus({preventScroll: true});
      hoverFocused = document.activeElement === input;
    };
    const hoverLeave = () => {
      if (hoverFocused && document.activeElement === input && !input.value.trim() && !mic?.busy) input.blur();
      hoverFocused = false;
    };
    listen(input, 'input', () => { hoverFocused = false; });
    const track = event => {
      const over = event.type === 'pointerenter' || inside(event.relatedTarget);
      if (over === pointerOver) return;
      pointerOver = over;
      if (over) hoverFocus(); else hoverLeave();
      tuck();
    };
    for (const target of new Set([host, form])) { listen(target, 'pointerenter', track); listen(target, 'pointerleave', track); }
    listen(form, 'focusin', tuck); listen(form, 'focusout', () => setTimeout(tuck));
  }

  // Measure at the compact width first so wrapping never oscillates between layouts.
  // Refreshes with an unchanged draft leave selection and textarea scrolling alone.
  let composerMeasure = '';
  function resizeComposer() {
    // A tucked line is measured again when it opens.
    if (disposed || form.hidden || !input.clientWidth || form.classList.contains('gchat-composer-tucked')) return;
    const signature = JSON.stringify([input.value, form.clientWidth, attachments.hidden, model.composer.sendLabel, !!mic?.wave.hidden]);
    if (signature === composerMeasure) return;
    composerMeasure = signature;
    const top = input.scrollTop;
    form.classList.remove('gchat-composer-expanded');
    input.style.height = '0px'; input.style.overflowY = 'hidden';
    const style = getComputedStyle(input), min = parseFloat(style.minHeight), max = parseFloat(style.maxHeight);
    const expanded = input.scrollHeight > min + 1 || input.value.includes('\n');
    form.classList.toggle('gchat-composer-expanded', expanded);
    const height = input.scrollHeight;
    input.style.height = Math.min(max, Math.max(min, height)) + 'px';
    input.style.overflowY = height > max ? 'auto' : 'hidden';
    input.scrollTop = document.activeElement === input && input.selectionEnd === input.value.length ? input.scrollHeight : top;
  }
  if (typeof ResizeObserver === 'function') {
    const composerResize = new ResizeObserver(resizeComposer);
    composerResize.observe(form);
    // The recording waveform narrows the text field without resizing the form; its appearing and going re-measure the draft.
    if (mic?.wave) composerResize.observe(mic.wave);
    cleanups.push(() => composerResize.disconnect());
  }

  // ---- geometry
  const shown = () => !disposed && root.isConnected && !root.closest('[inert]') && scroller.getClientRects().length > 0 && scroller.clientHeight > 0
    && getComputedStyle(root).visibility !== 'hidden';
  const nearBottom = () => scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 48;
  // Related rows live inside their group; a document-order selector keeps capture, visible keys and anchoring
  // on the real entries without ever reaching into a nested Signoff card's own conversation.
  const entryNodes = () => [...log.querySelectorAll(':scope > .gchat-msg[data-id], :scope > .gchat-ref-group > .gchat-ref-rows > .gchat-msg[data-id]')];
  function capture() {
    const edge = scroller.getBoundingClientRect().top;
    let anchorKey = null, anchorOffset = 0;
    for (const node of entryNodes()) {
      const box = node.getBoundingClientRect();
      if (box.bottom > edge + 1) { anchorKey = node.dataset.id; anchorOffset = box.top - edge; break; }
    }
    return {top: scroller.scrollTop, atBottom: nearBottom(), anchorKey, anchorOffset};
  }
  function restoreAnchor(anchor) {
    const node = anchor?.anchorKey != null && nodes.get(anchor.anchorKey);
    if (!node?.isConnected || !node.getClientRects().length) return false;
    const delta = node.getBoundingClientRect().top - scroller.getBoundingClientRect().top - anchor.anchorOffset;
    if (delta) { scroller.scrollTop += delta; lastTop = scroller.scrollTop; }
    return true;
  }
  function toBottom() {
    scroller.scrollTop = scroller.scrollHeight; lastTop = scroller.scrollTop;
    atBottom = true; unseen = 0; paintJump(); initial = false; pendingState = null; deferBottom = false;
  }
  // The way back to the end: a plain arrow once the reader is more than a screen above it, in words when something new arrived.
  function paintJump() {
    const above = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight;
    const words = unseen > 1 ? `${unseen} new messages ↓` : unseen ? 'New messages ↓' : '↓';
    if (jump.textContent !== words) jump.textContent = words;
    if (unseen) jump.removeAttribute('aria-label'); else jump.setAttribute('aria-label', 'Jump to the latest message');
    jump.hidden = atBottom || !(unseen || above > scroller.clientHeight);
  }
  function applyState(saved) {
    if (saved.atBottom) toBottom();
    else if (!restoreAnchor(saved)) { scroller.scrollTop = saved.top || 0; lastTop = scroller.scrollTop; }
    atBottom = nearBottom();
  }
  // Applies whatever was deferred while the container had no layout.
  function settle() {
    if (!shown()) return;
    if (pendingState && (model.entries.length || pendingState.atBottom)) { const saved = pendingState; pendingState = null; initial = false; deferBottom = false; applyState(saved); }
    else if (deferBottom || (initial && !pendingState && model.entries.length)) toBottom();
    atBottom = nearBottom();
    paintJump();
    lastState = capture();
  }
  const askOlder = () => { if (olderOnScroll && model.older.visible && !model.older.disabled && scroller.scrollTop <= OLDER_EDGE) emit('onOlder'); };
  listen(scroller, 'scroll', () => {
    const up = scroller.scrollTop < lastTop; lastTop = scroller.scrollTop;
    if (up) askOlder();
    atBottom = nearBottom();
    if (atBottom) unseen = 0;
    paintJump();
    if (shown()) lastState = capture();
    emit('onViewportChange');
  });
  // Without a mouse the caret stays where it is: focusing the text line would open the phone's keyboard over the messages.
  jump.onclick = () => { toBottom(); if (hoverDevice) input.focus(); emit('onViewportChange'); };
  cleanups.push(() => { jump.onclick = null; });
  if (olderOnScroll) {
    // A feed too short to scroll, or one resting at 0, fires no scroll event: wheel, touch and keys at the top cover it.
    let dragFrom = null;
    listen(scroller, 'wheel', event => { if (event.deltaY < 0) askOlder(); }, {passive: true});
    listen(scroller, 'touchstart', event => { dragFrom = scroller.scrollTop <= OLDER_EDGE && event.touches.length === 1 ? event.touches[0].clientY : null; }, {passive: true});
    listen(scroller, 'touchmove', event => { if (dragFrom != null && event.touches[0].clientY - dragFrom > OLDER_DRAG) { dragFrom = null; askOlder(); } }, {passive: true});
    listen(scroller, 'touchend', () => { dragFrom = null; }, {passive: true});
    listen(scroller, 'keydown', event => { if (event.target === scroller && ['PageUp', 'Home', 'ArrowUp'].includes(event.key)) askOlder(); });
  }
  // Per-element only: a container that gains layout (details, tab, dock) settles its deferred scroll; a bottom-pinned feed stays pinned.
  if (typeof ResizeObserver === 'function') {
    const resizes = new ResizeObserver(() => {
      if (disposed || !shown()) return;
      if (deferBottom || pendingState || initial) settle();
      else if (atBottom) { scroller.scrollTop = scroller.scrollHeight; lastTop = scroller.scrollTop; }
    });
    resizes.observe(scroller);
    cleanups.push(() => resizes.disconnect());
  }

  // ---- preview of a rendered link: one on-demand window, released on close and dispose
  let previewTrigger = null;
  const clearPreview = () => {
    previewContent.querySelectorAll('iframe').forEach(frame => { frame.src = 'about:blank'; });
    previewContent.replaceChildren();
  };
  const closePreview = (restoreFocus = true) => {
    clearPreview(); preview.hidden = true;
    if (restoreFocus && previewTrigger?.isConnected) previewTrigger.focus({preventScroll:true});
    previewTrigger = null;
  };
  cleanups.push(() => closePreview(false));
  const openPreview = (trigger, target, title) => {
    if (!target) return;
    if ((target.image || target.viewer && target.url.pathname === '/files/view') && options.onFilePreview) {
      closePreview(false);
      emit('onFilePreview', {href: target.url.href, title});
      return;
    }
    clearPreview(); previewTrigger = trigger;
    $q('.gchat-preview-title').textContent = title;
    $q('.gchat-preview-open').href = target.url.href;
    const media = document.createElement(target.image ? 'img' : 'iframe');
    media.referrerPolicy = 'no-referrer';
    if (target.image) {
      media.alt = title; media.decoding = 'async';
      media.src = target.viewer ? `/api/root/files/image${target.url.search}` : target.url.href;
      media.addEventListener('error', () => { if (media.isConnected) previewContent.textContent = 'This image could not be displayed.'; });
    } else {
      media.setAttribute('aria-label', title + ' preview');
      // Arbitrary websites retain their sandbox.
      if (!target.viewer) media.setAttribute('sandbox', 'allow-scripts allow-forms');
      media.src = target.url.href;
    }
    previewContent.append(media); preview.hidden = false;
    $q('[data-preview-close]').focus({preventScroll:true});
  };
  listen(preview, 'keydown', event => { if (event.key === 'Escape') { event.stopPropagation(); closePreview(); } });

  // ---- entries
  const entrySignature = entry => JSON.stringify([entry.speaker, entry.recorder, entry.text, entry.partial === true, entry.timestamp, entry.title, entry.showAuthor, entry.showAuthorName,
    entry.author?.name, entry.author?.avatarHtml, entry.notice, entry.activity, entry.collapsedSource, entry.referenceOnly === true, entry.referenceRow,
    (entry.references || []).map(ref => [ref.key, ref.label, !!ref.disabled, ref.value?.type, ref.value?.label, ref.value?.state, ref.value?.unavailable === true]),
    (entry.typedReferences || []).map(chatViewTypedSignature), (entry.actions || []).map(action => [action.key, action.label, !!action.disabled])]);
  const authorHtml = entry => entry.author && entry.showAuthor !== false
    ? `<div class="gchat-author">${entry.author.avatarHtml ? `<span class="gchat-avatar" aria-hidden="true">${entry.author.avatarHtml}</span>` : ''}<small class="gchat-author-name${entry.showAuthorName === false ? ' gchat-author-name-hidden' : ''}">${esc(entry.author.name || '')}</small></div>` : '';
  const titleHtml = entry => entry.title ? `<strong class="gchat-title">${esc(entry.title)}</strong>` : '';
  const markerHtml = notice => {
    if (notice?.activity) {
      const {nudgeCount, recipients = []} = notice.activity;
      const nudge = nudgeCount ? `${nudgeCount > 1 ? `${nudgeCount}× ` : ''}inbox nudge` : '';
      const fallback = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true" focusable="false"><rect x="4" y="6" width="16" height="13" rx="4"/><path d="M12 3v3M8 12h.01M16 12h.01M9 16h6"/></svg>';
      const icons = recipients.map(bot => `<span class="gchat-activity-recipient" role="img" aria-label="${esc(bot.name)}">${bot.glyphHtml || fallback}</span>`).join('');
      return `<span class="gchat-marker gchat-compact-activity">${nudge ? `<span>${esc(nudge)}</span>` : ''}${nudge && recipients.length ? ' <span>·</span> ' : ''}${recipients.length ? `<span>messaged</span>${icons}` : ''}</span>`;
    }
    if (!notice?.label) return '';
    const bots = notice.agentMessage?.recipients;
    if (!bots) return `<span class="gchat-marker">${esc(notice.label)}</span>`;
    const names = bots.map(bot => bot.name).join(', ');
    // glyphHtml is the locally generated agent glyph, never server-authored markup.
    return `<span class="gchat-marker gchat-agent-message" role="group" aria-label="${esc(`${notice.label} ${names}, ${bots.length} ${bots.length === 1 ? 'Bot' : 'Bots'}`)}">${esc(notice.label)}<span class="gchat-recipients">${bots.map(bot => `<span class="gchat-recipient" role="img" title="${esc(bot.name)}" aria-label="${esc(bot.name)}">${bot.glyphHtml || ''}</span>`).join('')}</span>${bots.length > 1 ? `${bots.length} Bots` : ''}</span>`;
  };
  const telegramBody = text => `<details class="gchat-body gchat-telegram"><summary><svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M21.4 3.6 18.1 20c-.2 1.2-.9 1.5-1.8.9l-5-3.7-2.4 2.3c-.3.3-.5.5-1 .5l.4-5.1L17.6 6.5c.4-.4-.1-.6-.6-.3L5.5 13.4.6 11.9c-1.1-.4-1.1-1.1.2-1.6L20 2.9c.9-.3 1.7.2 1.4.7Z"/></svg><span>Telegram</span></summary><span class="gchat-text">${esc(text)}</span></details>`;
  function addCopyButton(node, text, timestamp, markerOnly = false) {
    const body = node.querySelector('.gchat-body');
    if (!body || body.hidden || markerOnly || !String(text || '').trim()) return;
    const row = document.createElement('div'); row.className = 'gchat-bubble-row';
    body.before(row); row.append(body);
    const button = document.createElement('button');
    button.type = 'button'; button.className = 'gchat-copy';
    button.setAttribute('aria-label', 'Copy message');
    button.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="8" y="8" width="12" height="13" rx="2"/><path d="M16 8V5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v10a2 2 0 0 0 2 2h3"/></svg>';
    // The exact time stands beside Copy (css/chat-view.css) while that button is pointed at, focused or just pressed.
    const at = new Date(timestamp || NaN);
    if (Number.isFinite(at.getTime())) button.dataset.when = CHAT_VIEW_EXACT_TIME.format(at);
    row.append(button);
  }
  function paintTimestamps() {
    // A clock is shown when an hour has passed since the last one shown, and a day line with it when the date changes. Consecutive
    // messages of one agent stand closer together while no time comes between them. A missing time shows nothing and starts afresh.
    const now = new Date();
    let day = '', shownAt = NaN, previous = NaN, previousEntry = null;
    for (const entry of model.entries) {
      // References carry no time, and an activity row shows its own; neither belongs to an author's run.
      if (entry.referenceOnly || entry.activity) { previousEntry = null; continue; }
      const date = new Date(entry.timestamp || NaN), at = date.getTime(), known = Number.isFinite(at);
      const newDay = known && date.toDateString() !== day;
      const show = known && (newDay || !Number.isFinite(shownAt) || at < previous || at - shownAt >= 3600000);
      const node = nodes.get(entry.key);
      const sameAgent = (entry.speaker || 'agent') === 'agent' && previousEntry
        && (previousEntry.speaker || 'agent') === 'agent'
        && (entry.author?.id || entry.author?.name || '') === (previousEntry.author?.id || previousEntry.author?.name || '')
        && (entry.author?.avatarHtml || '') === (previousEntry.author?.avatarHtml || '');
      node.classList.toggle('gchat-continuation', !!sameAgent && known && Number.isFinite(previous) && !show);
      const dayLabel = show && newDay ? chatViewDayLabel(date, now) : '';
      const time = node.querySelector(':scope > .gchat-time'), dayLine = node.querySelector(':scope > .gchat-day');
      if ((time?.getAttribute('datetime') ?? null) !== (show ? date.toISOString() : null) || (dayLine?.textContent || '') !== dayLabel) {
        time?.remove(); dayLine?.remove();
        if (show) node.insertAdjacentHTML('afterbegin', (dayLabel ? `<div class="gchat-day">${esc(dayLabel)}</div>` : '') + chatViewTimestamp(date));
      }
      if (known && newDay) day = date.toDateString();
      if (show || !known) shownAt = at;
      previous = at; previousEntry = entry;
    }
  }
  // ---- record-thread reference rows and groups
  // A row is still the same authorized reference: the Task opener (or the existing reference opener through
  // data-ref-key) is the only navigation, and an unavailable row stays inert. Nothing is fetched here.
  const relatedGroupTitle = () => String(options.sourceTitle || '').trim() || 'Related work';
  const relatedGroupKey = firstKey => `${options.sourceKey || ''}|${firstKey}`;
  // The Focus status ball (Task) or the shared activity glyph (Action) leads the title. A missing state stays unknown:
  // the Task ball keeps its hollow unknown face and the Action meta simply omits a state word. Nothing defaults to Done.
  function paintReferenceRow(row, kind, label, state, available) {
    row.classList.add('gchat-ref-row', `gchat-ref-row-${kind}`);
    if (!available) row.classList.add('gchat-ref-row-unavailable');
    if (kind === 'task' && available) {
      const dot = document.createElement('span');
      dot.className = 'ball agfocus-task-state gchat-task-state' + chatViewStateClass(state);
      dot.setAttribute('aria-hidden', 'true');
      const core = document.createElement('span'); core.className = 'core'; dot.append(core);
      row.append(dot);
    } else if (kind === 'action') {
      const icon = document.createElement('span'); icon.className = 'gchat-ref-row-icon'; icon.setAttribute('aria-hidden', 'true');
      icon.innerHTML = CHAT_VIEW_ACTIVITY_ICON; row.append(icon);
    } else {
      // An unavailable Task has no trustworthy state face; the placeholder keeps its title aligned with the other rows.
      const icon = document.createElement('span'); icon.className = 'gchat-ref-row-icon'; icon.setAttribute('aria-hidden', 'true'); row.append(icon);
    }
    const title = document.createElement('span'); title.className = 'gchat-ref-row-title';
    title.textContent = label || (kind === 'task' ? 'Task' : 'Action'); row.append(title);
    const stateText = available ? chatViewStateText(state) : '';
    if (kind === 'task') {
      if (stateText || !available) {
        // The ball already shows a known Task state; its word stays clipped text for the accessible name.
        const hidden = document.createElement('small'); hidden.className = 'gchat-reference-state-hidden';
        hidden.textContent = available ? stateText : 'Unavailable reference'; row.append(hidden);
      }
    } else {
      const meta = document.createElement('span'); meta.className = 'gchat-ref-row-meta';
      meta.textContent = ['Action', available ? stateText : 'Unavailable'].filter(Boolean).join(' · ');
      row.append(meta);
    }
    return row;
  }
  const referenceRowSpan = (kind, label, state, available) => paintReferenceRow(document.createElement('div'), kind, label, state, available);
  function referenceRowButton(kind, label, state, available, refKey) {
    const button = document.createElement('button'); button.type = 'button';
    paintReferenceRow(button, kind, label, state, available);
    if (refKey != null) button.dataset.refKey = refKey;
    button.disabled = !available;
    return button;
  }
  // One reference-only entry becomes exactly one row. A related Task uses the existing typed Task opener; a related
  // Action keeps the ordinary reference descriptor (and its canonical value) so the existing onReference path opens it.
  function paintReferenceEntry(node, entry) {
    if (entry.referenceRow === 'action') {
      const reference = (entry.references || [])[0];
      if (!reference) { node.append(referenceRowSpan('action', entry.title || 'Action', '', false)); return; }
      const value = reference.value || {};
      node.append(referenceRowButton('action', reference.label || value.label, value.state, !reference.disabled && value.unavailable !== true, reference.key));
      return;
    }
    const ref = (entry.typedReferences || [])[0] || {};
    const available = ref.type === 'task' && ref.available !== false;
    const opener = options.onTask === undefined ? options.onReference : options.onTask;
    if (available && typeof opener === 'function') {
      const button = referenceRowButton('task', ref.label, ref.state, true, null);
      button.onclick = () => openRef(opener, ref, entry.key);
      node.append(button);
      return;
    }
    node.append(referenceRowButton('task', ref.label, ref.state, available, null));
  }
  // Task references stay in flat lists. Consecutive activity/action entries use a collapsed count,
  // styled like a system marker; expanding never navigates or changes the private message state.
  function relatedGroupNode(group) {
    let item = groupNodes.get(group.key);
    if (!item) {
      const el = document.createElement(group.kind === 'actions' ? 'details' : 'div');
      el.className = 'gchat-ref-group ' + (group.kind === 'actions' ? 'gchat-action-group' : 'gchat-ref-group-related');
      if (group.kind === 'actions') {
        const summary = document.createElement('summary');
        summary.innerHTML = '<span class="gchat-marker"></span><span class="gchat-action-chevron" aria-hidden="true">›</span>';
        el.append(summary);
      }
      el.setAttribute('role', 'group');
      const rows = document.createElement('div'); rows.className = 'gchat-ref-rows';
      el.append(rows);
      item = {el, rows, key: group.key};
      groupNodes.set(group.key, item);
    }
    item.kind = group.kind;
    item.entryKeys = new Set(group.entries.map(entry => entry.key));
    if (group.kind === 'actions') {
      const label = `${group.entries.length} ${group.entries.length === 1 ? 'action' : 'actions'}`;
      item.el.querySelector('.gchat-marker').textContent = label;
      item.el.setAttribute('aria-label', label);
      return item;
    }
    const title = relatedGroupTitle();
    item.el.setAttribute('aria-label', title === 'Related work' ? 'Related work' : `Related work in ${title}`);
    return item;
  }
  // Layout: groups preserve canonical entry order. Any other entry — a message, Signoff, Project or other record
  // kind — ends the run, so no unrelated content is swept into a parent group.
  function entryLayout(entries) {
    const groups = [], groupOf = new Map();
    let current = null;
    for (const entry of entries) {
      const kind = entry.activity || (referenceRows && entry.referenceOnly && entry.referenceRow === 'action') ? 'actions'
        : referenceRows && entry.referenceOnly && entry.referenceRow ? 'related' : null;
      if (kind) {
        if (!current || current.kind !== kind) { current = {key: relatedGroupKey(kind + ':' + entry.key), kind, entries: []}; groups.push(current); }
        current.entries.push(entry); groupOf.set(entry.key, current);
      } else current = null;
    }
    // Prepending older actions or appending a new action keeps the existing disclosure open.
    // When a message splits a run, at most one new run can retain the old container.
    const used = new Set();
    for (const group of groups) {
      const direct = groupNodes.get(group.key);
      const match = (direct && !used.has(direct.key) ? direct : null) || [...groupNodes.values()].find(item =>
        item.kind === group.kind && !used.has(item.key) && group.entries.some(entry => item.entryKeys?.has(entry.key)));
      if (match && !used.has(match.key)) group.key = match.key;
      if (used.has(group.key)) group.key += '|split:' + group.entries[0].key;
      used.add(group.key);
    }
    const items = [], seen = new Set();
    for (const entry of entries) {
      const group = groupOf.get(entry.key);
      if (!group) { items.push({entry}); continue; }
      if (seen.has(group.key)) continue;
      seen.add(group.key); items.push({group});
    }
    return {items, groups};
  }
  function referenceButtons(entry, refs, linkedRefs = [], node = null) {
    refs.className = 'gchat-references';
    const typedKeys = new Set((entry.typedReferences || []).filter(ref => ref?.type === 'table' || (entry.referenceOnly && ref?.type === 'task')).map(chatViewReferenceKey));
    const seen = new Set();
    const ordinary = [...(entry.references || []), ...linkedRefs].filter(ref => {
      const value = ref?.value;
      if (!value || !['table','task'].includes(value.type)) return true;
      const key = chatViewReferenceKey(value);
      if (seen.has(key) || typedKeys.has(key)) return false;
      seen.add(key); return true;
    });
    if (node) node._referenceByKey = new Map(ordinary.map(ref => [ref.key,ref]));
    let run = null;
    for (const ref of ordinary) {
      const kind = referenceRows && !entry.referenceOnly ? chatViewReferenceKind(ref) : '';
      if (kind) {
        // A message's own consecutive Task/Action references share one flat attachment list inside that message only.
        if (!run) {
          run = document.createElement('div');
          run.className = 'gchat-ref-group gchat-ref-group-inline';
          run.setAttribute('role', 'group'); run.setAttribute('aria-label', 'Related work');
          const rows = document.createElement('div'); rows.className = 'gchat-ref-rows';
          run.append(rows); refs.append(run);
        }
        const available = !ref.disabled && ref.value?.unavailable !== true;
        run.firstElementChild.append(referenceRowButton(kind, ref.label, ref.value?.state, available, ref.key));
        continue;
      }
      run = null;
      const button = document.createElement('button');
      button.type = 'button'; button.dataset.refKey = ref.key; button.disabled = !!ref.disabled;
      if (ref.value && ['table','task'].includes(ref.value.type)) {
        const onOpen = entry.referenceOnly ? null : options.onReference;
        const requestedKey = chatViewReferenceKey(ref.value);
        const paint = result => {
          const current = node?._referenceByKey?.get(ref.key)?.value;
          if (!current || chatViewReferenceKey(current)!==requestedKey) return;
          chatViewPaintReference(button,{...current,label:current.label || ref.label},ref.disabled ? {unresolved:true} : result,onOpen); button.dataset.refKey=ref.key;
        };
        paint(ref.disabled ? {unresolved:true} : referenceRuntime.read(ref.value,button,paint));
      } else {
        button.className='gchat-reference quiet';
        const label=document.createElement('span'); label.textContent=ref.label || ''; button.append(label);
      }
      refs.append(button);
    }
    return refs;
  }
  function paintEntry(entry) {
    let node = nodes.get(entry.key);
    const isNew = !node;
    if (isNew) { node = document.createElement('div'); nodes.set(entry.key, node); }
    const speaker = entry.speaker || 'agent';
    node.className = entry.activity ? 'gchat-msg gchat-activity-note' : entry.referenceOnly
      ? `gchat-msg gchat-reference-only${referenceRows && entry.referenceRow ? ' gchat-reference-row' : ''}`
      : `gchat-msg gchat-${speaker}${entry.recorder === 'agent' ? ' gchat-recorded-by-agent' : ''}`;
    node.classList.toggle('gchat-activity-marker', !!entry.notice?.activity);
    node.dataset.id = entry.key;
    if (entry.position != null) node.dataset.position = String(entry.position); else delete node.dataset.position;
    node._entry = entry;
    // Replayed entries keep their chips and keyboard focus.
    const signature = entrySignature(entry);
    if (node.chatSignature === signature) return {node, isNew};
    node.chatSignature = signature;
    node.classList.toggle('gchat-partial', entry.partial === true);
    const notice = entry.notice;
    if (speaker === 'notice' && notice && typeof notice.verified === 'boolean') node.dataset.verified = String(notice.verified); else delete node.dataset.verified;
    if (speaker === 'notice' && notice?.inputType) node.dataset.inputType = notice.inputType; else delete node.dataset.inputType;
    if (entry.activity) {
      const wasOpen = !!node.querySelector('details')?.open;
      disposeTyped(node);
      const activity = entry.activity;
      node.innerHTML = `<details class="task-activity-entry"><summary><span class="task-activity-preview">${esc(activity.preview)}</span><span class="task-activity-actor">${esc(activity.author)}</span><time class="task-activity-time" datetime="${esc(entry.timestamp || '')}" title="${esc(activity.dateTime)}">${esc(activity.time)}</time><span class="task-activity-chevron" aria-hidden="true">›</span></summary><div class="task-activity-detail">${activity.attribution ? `<p class="muted">${esc(activity.attribution)}</p>` : ''}<div class="task-activity-body">${chatViewMarkdown(entry.text)}</div></div></details>`;
      node.querySelector('details').open = wasOpen;
      const refs = referenceButtons(entry, document.createElement('div'), [], node);
      if (refs.childElementCount) node.querySelector('.task-activity-detail').append(refs);
      return {node, isNew};
    }
    if (entry.referenceOnly) {
      // Existing reference components only: no body, author, time or copy button. A related Task/Action is one
      // flat attachment row in a record thread; every other record kind keeps its typed component or reference buttons.
      for (const child of [...node.childNodes]) if (child !== node._typedHost) child.remove();
      if (referenceRows && entry.referenceRow) {
        disposeTyped(node);
        paintReferenceEntry(node, entry);
        return {node, isNew};
      }
      paintTyped(node, entry);
      const buttons = referenceButtons(entry, document.createElement('div'), [], node);
      if (buttons.childElementCount) node.append(buttons);
      return {node, isNew};
    }
    let body;
    if (entry.collapsedSource === 'telegram') body = telegramBody(entry.text);
    else if (speaker === 'agent' || entry.recorder === 'agent') body = `<div class="gchat-body md">${titleHtml(entry)}${chatViewMarkdown(entry.text)}</div>`;
    else if (speaker === 'notice') body = `<div class="gchat-body">${markerHtml(notice)}${notice?.markerOnly ? '' : `<span class="gchat-text">${esc(entry.text)}</span>`}</div>`;
    else body = `<div class="gchat-body">${titleHtml(entry)}<span class="gchat-text">${renderSafeLinks(entry.text)}</span></div>`;
    // A message that carries typed references keeps their host (and so its iframes) across repaints of everything else.
    if (node._typedHost) { for (const child of [...node.childNodes]) if (child !== node._typedHost) child.remove(); node.insertAdjacentHTML('afterbegin', authorHtml(entry) + body); }
    else node.innerHTML = authorHtml(entry) + body;
    const bodyNode = node.querySelector('.gchat-body');
    const linkedRefs = chatViewExtractTableLinks(bodyNode);
    const refs = (speaker === 'user' ? chatViewOwnerReferences(bodyNode)
      : speaker === 'agent' && entry.partial !== true && chatViewReferenceChips(bodyNode)) || document.createElement('div');
    referenceButtons(entry, refs, linkedRefs, node);
    if (refs.childElementCount) { if (node._typedHost) node._typedHost.before(refs); else node.append(refs); }
    paintTyped(node, entry);
    if (entry.actions?.length) {
      const actions = document.createElement('div');
      actions.className = 'gchat-entry-actions';
      for (const action of entry.actions) {
        const button = document.createElement('button');
        button.type = 'button'; button.className = 'quiet'; button.dataset.entryAction = action.key; button.disabled = !!action.disabled; button.textContent = action.label || '';
        actions.append(button);
      }
      node.append(actions);
    }
    addCopyButton(node, entry.text, entry.timestamp, notice?.markerOnly);
    return {node, isNew};
  }
  function disposeTyped(node) {
    for (const item of node._typed?.values() || []) item.dispose();
    node._typed?.clear();
    for (const container of node._typedGroups?.values() || []) container.remove();
    node._typedGroups?.clear();
    node._typedHost?.remove(); node._typedHost = null;
  }
  // Keys of the last CHAT_VIEW_LIVE_BROWSERS rows as rendered; a browser reference in any other row is a chip.
  let liveKeys = new Set();
  // A row that only moved into or out of that window keeps its signature, so its browser references are looked at again here; rows whose
  // mode is already right are not repainted (a live iframe survives every other repaint of its message).
  function refreshBrowserModes() {
    for (const entry of model.entries) {
      const node = nodes.get(entry.key);
      if (!node?._typed?.size) continue;
      const wanted = liveKeys.has(entry.key);
      let stale = false;
      for (const [key, item] of node._typed) if (item.live !== undefined && item.live !== (wanted || !!node._opened?.has(key))) stale = true;
      if (stale && node._entry) paintTyped(node, node._entry);
    }
  }
  function paintTyped(node, entry) {
    // Agent references are retired: one from an older message or server is not drawn.
    const refs = (entry.referenceOnly || (entry.speaker === 'agent' && entry.partial !== true) ? (entry.typedReferences || []) : []).filter(ref => ref.type !== 'agent');
    if (!refs.length) { if (node._typedHost) disposeTyped(node); return; }
    if (!node._typedHost) {
      node._typedHost = document.createElement('div'); node._typedHost.className = 'gchat-typed';
      node._typed = new Map(); node._typedGroups = new Map(); node.append(node._typedHost);
    }
    const next = new Map(), sequence = [];
    for (const ref of refs) {
      const key = chatViewTypedKey(ref), signature = chatViewTypedSignature(ref);
      if (next.has(key)) continue;
      const available = ref.available !== false, route = chatViewTypedRoute(ref);
      let item = node._typed.get(key);
      // Only the browser cards of the last rows are live; an older one is a chip until the reader opens it, and a card that is expanded or
      // holds focus is not taken away (it is looked at again on the next render).
      let live = true;
      if (ref.type === 'browser' && available) {
        live = liveKeys.has(entry.key) || !!node._opened?.has(key) || !!(item?.live && item.holds?.());
      }
      // A change of availability, route or live/chip mode replaces the item; only otherwise is it updated in place.
      if (item && (item.available !== available || item.route !== route || (item.live !== undefined && ref.type === 'browser' && item.live !== live))) { item.dispose(); item = null; }
      if (item && item.signature !== signature) {
        if (item.update?.(ref)) item.signature = signature; else { item.dispose(); item = null; }
      }
      if (!item) {
        const onBrowserOpen = () => { (node._opened ||= new Set()).add(key); if (node._entry) paintTyped(node, node._entry); };
        item = chatViewTypedMount(ref, node._typedHost, {...options, referenceRuntime, browserLive: live, onBrowserOpen, openRef}, entry.key);
        item.signature = signature; item.available = available; item.route = route;
      }
      next.set(key, item);
      // Only a resolved Task is a flat attachment row; every other typed reference keeps its own component.
      sequence.push({key, view: item, kind: ['table', 'task'].includes(ref.type) && available ? 'attachment' : null});
    }
    for (const [key, item] of node._typed) if (!next.has(key)) item.dispose();
    node._typed = next;
    // Consecutive attachments share a group while retaining canonical reference order.
    const slots = [];
    let run = null;
    for (const mounted of sequence) {
      if (mounted.kind) { if (!run || run.kind !== mounted.kind) slots.push(run = {kind: mounted.kind, items: []}); run.items.push(mounted); }
      else { run = null; slots.push({view: mounted.view}); }
    }
    const groups = new Map();
    for (const slot of slots) {
      if (!slot.items) { slot.el = slot.view.el; continue; }
      const key = JSON.stringify([slot.kind, slot.items[0].key]);
      let container = node._typedGroups.get(key);
      if (!container) {
        container = document.createElement('div'); container.className = 'gchat-attachment';
        container.setAttribute('role', 'group'); container.setAttribute('aria-label', 'Table and record references');
      }
      groups.set(key, container);
      let rowCursor = container.firstChild;
      for (const row of slot.items) {
        const el = row.view.el;
        if (el === rowCursor) rowCursor = rowCursor.nextSibling; else container.insertBefore(el, rowCursor);
      }
      slot.el = container;
    }
    for (const [key, container] of node._typedGroups) if (!groups.has(key)) container.remove();
    node._typedGroups = groups;
    let cursor = node._typedHost.firstChild;
    for (const slot of slots) { if (slot.el === cursor) cursor = cursor.nextSibling; else node._typedHost.insertBefore(slot.el, cursor); }
  }
  // Entries arrive in canonical order; nodes are reused and moved only when their position changes.
  function reconcile(list, host, map, paint) {
    const keep = new Set(list.map(item => item.key));
    for (const [key, node] of map) if (!keep.has(key)) { disposeTyped(node); node.remove(); map.delete(key); }
    let cursor = host.firstChild;
    for (const item of list) {
      const {node} = paint(item);
      if (node === cursor) cursor = cursor.nextSibling; else host.insertBefore(node, cursor);
    }
  }
  // Flat attachment containers wrap their existing entry nodes; no entry is recreated, so typed components and
  // Signoff controllers survive a regroup. A removed run drops its container without touching any row node.
  function reconcileEntries(entries) {
    const {items, groups} = entryLayout(entries);
    const live = new Set(groups.map(group => group.key));
    for (const [key, item] of groupNodes) if (!live.has(key)) { item.el.remove(); groupNodes.delete(key); }
    const keep = new Set(entries.map(entry => entry.key));
    for (const [key, node] of nodes) if (!keep.has(key)) { disposeTyped(node); node.remove(); nodes.delete(key); }
    let cursor = log.firstChild;
    for (const item of items) {
      if (item.group) {
        const group = relatedGroupNode(item.group);
        let rowCursor = group.rows.firstChild;
        for (const entry of item.group.entries) {
          const {node} = paintEntry(entry);
          if (node === rowCursor) rowCursor = rowCursor.nextSibling; else group.rows.insertBefore(node, rowCursor);
        }
        if (group.el === cursor) cursor = cursor.nextSibling; else log.insertBefore(group.el, cursor);
        continue;
      }
      const {node} = paintEntry(item.entry);
      if (node === cursor) cursor = cursor.nextSibling; else log.insertBefore(node, cursor);
    }
  }

  // ---- pending receipts: normalized by the controller; the view only draws them
  function paintPending(item) {
    let node = pendingNodes.get(item.key);
    if (!node) { node = document.createElement('div'); pendingNodes.set(item.key, node); }
    const speaker = item.speaker === 'notice' ? 'notice' : 'user';
    node.className = `gchat-msg gchat-pending gchat-${speaker}`;
    node._entry = item;
    node.dataset.inputId = item.key; node.dataset.state = item.state || ''; node.dataset.inputType = item.inputType || '';
    node.dataset.resendable = String(!!item.resendable);
    const signature = JSON.stringify([item.state, item.stateLabel, item.text, item.notice?.label, !!item.resendable, item.collapsedSource,
      item.timestamp, (item.actions || []).map(action => [action.key, action.label, !!action.disabled, action.title || ''])]);
    if (node.chatSignature !== signature) {
      node.chatSignature = signature;
      const actions = (item.actions || []).map(action => `<button type="button" class="quiet" data-pending-action="${esc(action.key)}" data-${esc(action.key)}="${esc(item.key)}" ${action.disabled ? `disabled${action.title ? ` title="${esc(action.title)}"` : ''}` : ''}>${esc(action.label)}</button>`).join('');
      node.innerHTML = `${item.collapsedSource === 'telegram' ? telegramBody(item.text) : `<div class="gchat-body">${markerHtml(item.notice)}${item.text ? `<span class="gchat-text">${speaker === 'user' ? renderSafeLinks(item.text) : esc(item.text)}</span>` : ''}</div>`}
        <span class="gchat-state" data-state="${esc(item.state || '')}">${esc(item.stateLabel || '')}</span>
        ${actions ? `<span class="gchat-pending-actions">${actions}</span>` : ''}`;
      if (speaker === 'user' && !item.collapsedSource) {
        const refs = chatViewOwnerReferences(node.querySelector('.gchat-body'));
        if (refs) node.insertBefore(refs, node.querySelector('.gchat-state'));
      }
      addCopyButton(node, item.text, item.timestamp);
    }
    return {node};
  }

  // ---- fields
  function paintComposer() {
    const c = model.composer;
    form.hidden = !!c.hidden;
    input.disabled = !!c.inputDisabled;
    if (attach) attach.disabled = !!c.inputDisabled || !!c.filesDisabled;
    mic?.setLocked(!!c.hidden || !!c.inputDisabled, c.disabledReason || '');
    // A control that is off says why, in plain words, and says what it is for again when it is on.
    const why = c.inputDisabled ? c.disabledReason || '' : '';
    if (c.inputDisabled) input.title = why; else input.removeAttribute('title');

    if (attach) attach.title = c.inputDisabled ? why || 'Attach files' : c.filesDisabled ? c.filesReason || 'Attach files' : 'Attach files';
    const files = c.attachments || [];
    attachments.hidden = !files.length;
    const signature = JSON.stringify([files, !!c.filesDisabled, c.filesReason || '']);
    if (attachments.signature !== signature) {
      attachments.signature = signature;
      attachments.innerHTML = files.map(file => {
        const kind = chatViewFileKind(file.name);
        return `<span class="gchat-file-choice gchat-file-card" data-file-kind="${kind[0]}">${chatViewFileFace(file.name, kind)}<button type="button" data-remove-attachment="${esc(file.key)}" aria-label="Remove ${esc(file.name)}" ${c.filesDisabled ? `disabled title="${esc(c.filesReason || '')}"` : ''}>×</button></span>`;
      }).join('');
    }
    paintSend();
    input.placeholder = c.placeholder; input.setAttribute('aria-label', c.ariaLabel);
    if (input.maxLength !== c.maxLength) input.maxLength = c.maxLength;
    resizeComposer();
  }
  // While the agent works and nothing is typed or attached, Send is Stop (`composer.stop`): one press stops the agent. Typing
  // anything turns it back into Send, so a message can still go in mid-turn.
  // A recording in progress (or being turned into text) is a message on its way, so the button stays Send.
  const stopMode = () => !!model.composer.stop && !model.composer.hidden && !input.value.trim() && !(model.composer.attachments || []).length && !mic?.busy;
  function paintSend() {
    const c = model.composer, stopping = stopMode(), label = stopping ? 'Stop' : c.sendLabel;
    send.type = stopping ? 'button' : 'submit';
    send.disabled = stopping ? !!c.stopDisabled : !!c.sendDisabled;
    send.title = stopping ? c.stopTitle || 'Stop' : c.sendDisabled ? (c.inputDisabled && c.disabledReason) || c.sendingReason || '' : '';
    if (!send.title) send.removeAttribute('title');
    send.classList.toggle('gchat-stop', stopping);
    if (send.dataset.label === label) return;
    send.dataset.label = label; send.setAttribute('aria-label', label);
    send.classList.toggle('gchat-icon-send', label === 'Send' || label === 'Stop');
    send.innerHTML = label === 'Send' ? '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5m-7 7 7-7 7 7"/></svg>'
      : label === 'Stop' ? '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="7" y="7" width="10" height="10" rx="2" fill="currentColor"/></svg>' : esc(label);
  }
  function paintOlder() {
    olderButton.hidden = olderOnScroll || !model.older.visible;
    olderButton.disabled = !!model.older.disabled;
    olderButton.textContent = model.older.label;
  }
  // ---- the message line: {text, role, actions: [{label, run}], brief}. A brief line goes by itself or on the next key press.
  const lineOf = () => {
    const theirs = model.banner.text && model.banner.text !== closedText ? model.banner : null;
    return ownFirst ? ownLine || theirs : theirs || ownLine;
  };
  const lineMark = line => JSON.stringify([line.text, line.role, !!line.brief, (line.actions || []).map(action => action.label)]);
  function paintBanner() {
    const line = lineOf(), same = !!line && !!lineShown && lineMark(line) === lineMark(lineShown);
    lineShown = line;
    banner.hidden = !line;
    if (same) return;                              // the buttons read `lineShown`, so the same words keep them and their focus
    clearTimeout(lineTimer);
    banner.replaceChildren();
    if (!line) return;
    banner.setAttribute('role', line.role || 'status');
    banner.append(elt('span', 'gchat-banner-text', line.text));
    (line.actions || []).forEach((action, index) => {
      const button = elt('button', 'btn-line btn-sm', action.label); button.type = 'button';
      button.onclick = () => pressLine(button, index);
      banner.append(button);
    });
    const shut = elt('button', 'gchat-banner-close'); shut.type = 'button'; shut.setAttribute('aria-label', 'Close message');
    shut.innerHTML = '<svg viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><path d="M3.5 3.5l7 7M10.5 3.5l-7 7"/></svg>';
    shut.onclick = () => { closeLine(); (hoverDevice && !input.disabled && !form.hidden ? input : scroller).focus({preventScroll: true}); };
    banner.append(shut);
    if (line.brief) waitLine();
  }
  function waitLine() {
    lineTimer = setTimeout(() => { if (banner.matches(':hover, :focus-within')) waitLine(); else closeLine(); },
      lineShown?.role === 'alert' ? BRIEF_ERROR_MS : BRIEF_MS);
  }
  // A closed controller line stays closed until the controller says something else, or nothing.
  function closeLine() {
    if (lineShown && lineShown === ownLine) { ownLine = null; ownFirst = false; } else closedText = model.banner.text;
    paintBanner();
  }
  function pressLine(button, index) {
    const action = lineShown?.actions?.[index];
    if (!action) return;
    if (lineShown === ownLine) closeLine(); else button.disabled = true;
    Promise.resolve().then(() => action.run()).catch(() => {}).finally(() => { button.disabled = false; });
  }
  // The view's own line. `stay` keeps it until it is closed; the returned function takes it away.
  function sayLine(text, {error = false, stay = false, actions = []} = {}) {
    if (disposed || !text) return () => {};
    const mine = ownLine = {text, role: error ? 'alert' : 'status', brief: !stay, actions};
    ownFirst = true; lineShown = null; paintBanner();
    return () => { if (!disposed && ownLine === mine) { ownLine = null; ownFirst = false; paintBanner(); } };
  }
  // Opens a reference. An opener that fails, or answers `false`, says so here while this chat is still on screen.
  function openRef(opener, ref, entryKey) {
    const failed = () => { if (shown()) sayLine(ref?.type === 'task' ? 'Couldn’t open this task.' : 'Couldn’t open this link.', {error: true}); };
    if (disposed) return;
    let opening;
    try { opening = opener(ref, entryKey); } catch (_) { failed(); return; }
    Promise.resolve(opening).then(opened => { if (opened === false) failed(); }, failed);
  }
  function paintEmpty() {
    const {text, action} = model.empty;
    emptyNote.hidden = !text;
    emptyNote.replaceChildren();
    if (!text) return;
    const line = document.createElement('p'); line.textContent = text; emptyNote.append(line);
    if (action) {
      const button = document.createElement('button');
      button.type = 'button'; button.className = 'quiet'; button.dataset.emptyAction = action.key; button.textContent = action.label || '';
      emptyNote.append(button);
    }
  }
  let emptySignature = '';

  function render(patch = {}, opts = {}) {
    if (disposed) return;
    const mode = opts.scroll || 'auto';
    const visible = shown();
    const wasBottom = initial || (visible ? nearBottom() : atBottom);
    const anchor = visible && !pendingState && (mode === 'prepend' || mode === 'preserve' || (mode === 'auto' && !wasBottom)) ? capture() : null;
    const before = new Set(nodes.keys());
    if (patch.composer) { Object.assign(model.composer, patch.composer); paintComposer(); }
    if (patch.older) { Object.assign(model.older, patch.older); paintOlder(); }
    if (patch.banner) {
      const next = {text: '', role: 'status', ...patch.banner};
      if (next.brief || next.text !== closedText) closedText = '';
      if (next.text && next.text !== model.banner.text) ownFirst = false;
      model.banner = next; paintBanner();
    }
    if (patch.empty) {
      model.empty = {text: '', action: null, ...patch.empty};
      const signature = JSON.stringify(model.empty);
      if (signature !== emptySignature) { emptySignature = signature; paintEmpty(); }
    }
    let appended = 0;
    if (patch.entries) {
      model.entries = patch.entries;
      liveKeys = new Set(model.entries.slice(-CHAT_VIEW_LIVE_BROWSERS).map(entry => entry.key));
      reconcileEntries(model.entries);
      refreshBrowserModes();
      const liveReferences = model.entries.flatMap(entry => [
        ...(entry.references || []).filter(ref => !ref.disabled).map(ref => ref.value), ...(entry.typedReferences || []).filter(ref => ref.type === 'table' || ref.type === 'task'),
      ]);
      for (const node of nodes.values()) for (const ref of node._referenceByKey?.values() || []) if (!ref.disabled) liveReferences.push(ref.value);
      referenceRuntime.retain(liveReferences.filter(ref => ref && ['table', 'task'].includes(ref.type) && !ref.unavailable && ref.available !== false).map(chatViewReferenceKey));
      paintTimestamps();
      let last = -1;
      model.entries.forEach((entry, index) => { if (before.has(entry.key)) last = index; });
      model.entries.forEach((entry, index) => { if (index > last && !before.has(entry.key) && entry.speaker === 'agent') appended++; });
    }
    if (patch.pending) { model.pending = patch.pending; reconcile(model.pending, pendingHost, pendingNodes, paintPending); }
    if (!visible) {
      if (mode === 'bottom') deferBottom = true;
      return;
    }
    if (mode === 'bottom') toBottom();
    else if (pendingState) settle();
    else if (initial && model.entries.length) toBottom();
    else if (anchor) {
      restoreAnchor(anchor);
      if (mode === 'auto') unseen += appended;
    } else if (mode === 'auto' && wasBottom) toBottom();
    atBottom = nearBottom();
    if (atBottom) unseen = 0;
    paintJump();
    lastState = capture();
    emit('onViewportChange');
  }

  // ---- interaction
  // safe-links.js stops propagation at document capture. Handle plain file clicks at that same phase.
  listen(document, 'click', event => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const link = event.target instanceof Element && event.target.closest('.gchat-body a.safe-link');
    if (!link || !root.contains(link)) return;
    const target = chatViewReferenceTarget(link.href);
    if (!target?.viewer || target.url.pathname !== '/files/view') return;
    event.preventDefault();
    openPreview(link, target, link.textContent.trim() || link.querySelector('img')?.alt || target.path.split('/').pop() || 'File');
  }, true);
  listen(root, 'click', event => {
    const copy = event.target.closest('.gchat-copy');
    if (copy) {
      const text = copy.closest('.gchat-msg')?._entry?.text;
      if (typeof text !== 'string') return;
      copyText(text).then(() => {
        if (disposed || !copy.isConnected) return;
        copy.setAttribute('aria-label', 'Copied'); copy.classList.add('copied');
        const timer = setTimeout(() => {
          copyTimers.delete(timer); copy.setAttribute('aria-label', 'Copy message'); copy.classList.remove('copied');
        }, 1400);
        copyTimers.add(timer);
      }).catch(() => { sayLine('Couldn’t copy the message. Select the text and copy it yourself.', {error: true}); });
      return;
    }
    const chip = event.target.closest('[data-preview-href]');
    if (chip) { openPreview(chip, chatViewReferenceTarget(chip.dataset.previewHref), chip.dataset.previewTitle); return; }
    if (event.target.closest('[data-preview-close]')) { closePreview(); return; }
    const entryNode = event.target.closest('.gchat-msg[data-id]');
    const ref = event.target.closest('[data-ref-key]');
    if (ref && entryNode) {
      const reference = entryNode._referenceByKey?.get(ref.dataset.refKey) || entryNode._entry?.references?.find(item => item.key === ref.dataset.refKey);
      let value = reference?.value;
      if (value?.type === 'table' && !Object.hasOwn(value, 'project_id') && !value.project_slug) {
        const located = referenceRuntime.located(value);
        value = located && {...value, ...located};
      }
      if (reference && value && !reference.disabled && !ref.disabled && typeof options.onReference === 'function') openRef(options.onReference, value, entryNode.dataset.id);
      return;
    }
    const entryAction = event.target.closest('[data-entry-action]');
    if (entryAction && entryNode) { emit('onEntryAction', entryAction.dataset.entryAction, entryNode.dataset.id); return; }
    const pendingAction = event.target.closest('[data-pending-action]');
    if (pendingAction) { emit('onPendingAction', pendingAction.dataset.pendingAction, pendingAction.closest('[data-input-id]')?.dataset.inputId); return; }
    const emptyAction = event.target.closest('[data-empty-action]');
    if (emptyAction) emit('onEmptyAction', emptyAction.dataset.emptyAction);
  });
  olderButton.onclick = () => emit('onOlder');
  cleanups.push(() => { olderButton.onclick = null; });
  listen(input, 'input', () => { if (lineShown?.brief) closeLine(); resizeComposer(); paintSend(); emit('onDraft', input.value); });
  listen(send, 'click', () => { if (send.type === 'button' && stopMode() && !send.disabled) emit('onStop'); });
  if (picker) {
    listen(input, 'paste', event => {
      const data = event.clipboardData;
      const files = data?.files?.length ? [...data.files] : [...(data?.items || [])]
        .filter(item => item.kind === 'file').map(item => item.getAsFile()).filter(Boolean);
      let text = data?.getData('text/plain') || '';
      // A long paste travels as a text file, so the message limit cannot cut it short.
      const long = text.length > LONG_PASTE_CHARS && !attach.disabled;
      if (long) { files.push(new File([text], 'pasted-text.txt', {type: 'text/plain'})); text = ''; }
      if (!files.length) return; // Ordinary text pastes keep the browser's editing behaviour.
      event.preventDefault();
      if (attach.disabled) return;
      if (text) {
        input.setRangeText(text, input.selectionStart, input.selectionEnd, 'end');
        resizeComposer(); emit('onDraft', input.value);
      }
      emit('onFiles', files);
    });
    listen(attach, 'click', () => picker.click());
    listen(picker, 'change', () => { emit('onFiles', [...picker.files]); picker.value = ''; });
    listen(attachments, 'click', event => {
      const button = event.target.closest('[data-remove-attachment]');
      if (button && !button.disabled) emit('onAttachmentRemove', button.dataset.removeAttachment);
    });
    let depth = 0;
    const fileDrag = event => [...(event.dataTransfer?.types || [])].includes('Files');
    const clearDrop = () => { depth = 0; root.classList.remove('gchat-file-drop'); };
    for (const target of host.contains(form) ? [host] : [host, form]) {
      listen(target, 'dragenter', event => { if (fileDrag(event)) { event.preventDefault(); depth++; if (!attach.disabled) root.classList.add('gchat-file-drop'); } });
      listen(target, 'dragover', event => { if (fileDrag(event)) { event.preventDefault(); event.dataTransfer.dropEffect = attach.disabled ? 'none' : 'copy'; } });
      listen(target, 'dragleave', event => { if (fileDrag(event) && --depth <= 0) clearDrop(); });
      listen(target, 'drop', event => { if (fileDrag(event)) { event.preventDefault(); clearDrop(); if (!attach.disabled) emit('onFiles', [...event.dataTransfer.files]); } });
    }
    cleanups.push(clearDrop);
  }
  // Read at the key press, so a mouse connected later counts.
  const touchOnly = () => typeof matchMedia === 'function' && matchMedia('(pointer: coarse)').matches && !matchMedia('(any-pointer: fine)').matches;
  listen(input, 'keydown', event => {
    // Enter sends and Shift+Enter makes a new line. On a touch screen without a mouse Enter makes the new line and the round button sends,
    // because its keyboard has no Shift+Enter. Ctrl/Meta+Enter always sends, and a composition in progress (IME) is never interrupted.
    if (event.key !== 'Enter' || event.isComposing) return;
    if (event.ctrlKey || event.metaKey || (!event.shiftKey && !touchOnly())) { event.preventDefault(); form.requestSubmit(); }
  });
  // ArrowUp in an empty composer recalls the owner's previous message here; further presses walk back, ArrowDown walks forward
  // to the empty draft. A key another handler took (the command menu), a modifier, an IME composition or a locked input is left alone.
  let recall = null;
  listen(input, 'keydown', event => {
    if (event.defaultPrevented || event.isComposing || event.keyCode === 229 || event.shiftKey || event.ctrlKey || event.altKey || event.metaKey) return;
    if (model.composer.hidden || model.composer.inputDisabled || input.disabled || input.readOnly) return;
    const result = chatInputRecallModel.step(recall, event.key, input.value, chatInputRecallModel.history(model.entries, model.pending));
    if (!result) return;
    event.preventDefault();
    recall = result.state;
    if (input.value === result.text) return;
    input.value = result.text;
    input.setSelectionRange(result.text.length, result.text.length);
    input.dispatchEvent(new Event('input', {bubbles: true}));
  });
  listen(form, 'submit', event => {
    event.preventDefault();
    // inputDisabled only locks editing: a visible, enabled Send (a retry of a locked draft) still dispatches.
    if (model.composer.hidden || send.disabled) return;
    // Send while recording means stop, turn the words into text and send them with the draft.
    if (mic?.busy) {
      mic.sendWhenDone(() => { if (!disposed && (input.value.trim() || (model.composer.attachments || []).length)) form.requestSubmit(); });
      return;
    }
    emit('onSubmit', input.value);
  });

  paintComposer(); paintOlder();
  ready = true; tuck();
  return {
    root,
    elements: {scroll: scroller, log, pending: pendingHost, composer: form, input, send, older: olderButton, jump, banner, empty: emptyNote},
    render,
    say: sayLine,
    setDraft(text) { const value = String(text ?? ''); if (!disposed && input.value !== value) { input.value = value; recall = null; resizeComposer(); paintSend(); } },
    getDraft: () => input.value,
    focusComposer() { if (!disposed && !input.disabled && !form.hidden) input.focus(); },
    getScrollState() { if (!disposed && shown()) lastState = capture(); return {...lastState}; },
    setScrollState(saved) {
      if (disposed || !saved) return;
      pendingState = {top: saved.top || 0, atBottom: !!saved.atBottom, anchorKey: saved.anchorKey ?? null, anchorOffset: saved.anchorOffset || 0};
      initial = false; deferBottom = false;
      settle();
    },
    layout() { if (disposed) return; resizeComposer(); settle(); emit('onViewportChange'); },
    scrollToBottom() { if (!disposed && shown()) { toBottom(); lastState = capture(); emit('onViewportChange'); } else if (!disposed) deferBottom = true; },
    isAtBottom: () => (shown() ? nearBottom() : atBottom),
    getVisibleKeys() {
      if (disposed || !shown()) return [];
      const edge = scroller.getBoundingClientRect(), keys = [];
      for (const node of entryNodes()) {
        const box = node.getBoundingClientRect();
        if (box.bottom > edge.top && box.top < edge.bottom) keys.push(node.dataset.id);
      }
      return keys;
    },
    dispose() {
      if (disposed) return;
      disposed = true;
      cleanups.splice(0).forEach(cleanup => cleanup());
      referenceRuntime.dispose();
      for (const node of nodes.values()) disposeTyped(node);
      nodes.clear(); pendingNodes.clear();
      groupNodes.clear();
      input.disabled = true; send.disabled = true;
      form.remove(); banner.remove(); root.remove();
    },
  };
}
