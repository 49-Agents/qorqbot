// The one chat view (agent chat, record threads, Action discussions). It stores no draft, never sorts and never acknowledges:
// controllers hand it normalized data and receive callbacks. Its only requests are reads of referenced tables and tasks.
const CHAT_VIEW_TIME = new Intl.DateTimeFormat(undefined, {hour: '2-digit', minute: '2-digit'});
const CHAT_VIEW_FULL_TIME = new Intl.DateTimeFormat(undefined, {dateStyle: 'full', timeStyle: 'long'});
const CHAT_VIEW_EXACT_TIME = new Intl.DateTimeFormat(undefined, {dateStyle: 'medium', timeStyle: 'medium'});

// ---- Markdown
function chatViewInline(text) {
  return text.split(/(`[^`\n]+`)/g).map(part => part.length > 2 && part.startsWith('`') && part.endsWith('`') ? `<code>${esc(part.slice(1, -1))}</code>`
    // emphasis applies only outside the anchors of the shared link renderer, which land at the odd places
    : renderSafeLinks(part).split(/(<a class="safe-link"[^>]*>(?:<img [^>]*>|[^<]*)<\/a>)/g).map((piece, index) => index % 2 ? piece : piece
      .replace(/\*\*(?=\S)([^*\n]+?)(?<=\S)\*\*/g, '<strong>$1</strong>')
      .replace(/(^|[^*\w])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![*\w])/g, '$1<em>$2</em>')).join('')).join('');
}
// Outer pipes are optional; a pipe inside a closed code span, or escaped, does not split.
function chatViewTableCells(line) {
  const text = line.trim(), cells = [''];
  let code = false, split = false;
  for (const {0: token, index} of text.matchAll(/\\[|\\]|[^]/g)) {
    if (token === '`') code = !code && text.includes('`', index + 1);
    split = token === '|' && !code;
    if (split) cells.push('');
    else cells[cells.length - 1] += token === '\\|' ? '|' : token;
  }
  if (split) cells.pop();
  if (text.startsWith('|')) cells.shift();
  return cells.map(cell => cell.trim());
}
// items: {tag, indent, text}; deeper indentation nests
function chatViewList(items) {
  let html = '';
  const open = [];
  for (const {tag, indent, text} of items) {
    while (open.length > 1 && indent < open.at(-1).indent) html += `</li></${open.pop().tag}>`;
    const top = open.at(-1);
    if (!top || indent > top.indent) {
      html += `<${tag}><li>`;
      open.push({tag, indent});
    } else if (top.tag !== tag) {
      html += `</li></${top.tag}><${tag}><li>`;
      open[open.length - 1] = {tag, indent};
    } else html += '</li><li>';
    html += chatViewInline(text);
  }
  while (open.length) html += `</li></${open.pop().tag}>`;
  return html;
}
function chatViewMarkdown(source) {
  const lines = String(source ?? '').replace(/\r\n?/g, '\n').split('\n'), out = [];
  let kind = '', held = [];
  // at most one block (p, blockquote or list) is open
  const open = (next = '') => {
    if (next === kind) return;
    if (held.length) out.push(kind === 'list' ? chatViewList(held) : `<${kind}>${held.map(chatViewInline).join('<br>')}</${kind}>`);
    kind = next;
    held = [];
  };
  const align = cell => !/^:?-{3,}:?$/.test(cell) ? null : cell.endsWith(':') ? (cell.startsWith(':') ? 'center' : 'right') : cell.startsWith(':') ? 'left' : '';
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    let match;
    if (/^\s*```\s*[\w+-]{0,20}\s*$/.test(line)) {
      open();
      const code = [];
      while (++i < lines.length && !/^\s*```\s*$/.test(lines[i])) code.push(lines[i]);
      out.push(`<pre><code>${esc(code.join('\n'))}</code></pre>`);
    } else if (!line.trim()) open();
    else if ((match = /^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$/.exec(line))) {
      open();
      out.push(`<p class="gc-heading">${chatViewInline(match[1])}</p>`);
    } else if ((match = /^(\s*)(?:([-*+])|\d{1,3}[.)])\s+(.+)$/.exec(line))) {
      open('list');
      held.push({tag: match[2] ? 'ul' : 'ol', indent: match[1].replace(/\t/g, '    ').length, text: match[3]});
    } else if ((match = /^\s*>\s?(.*)$/.exec(line))) {
      open('blockquote');
      held.push(match[1]);
    } else {
      open('p');
      const head = line.includes('|') && lines[i + 1]?.includes('|') ? chatViewTableCells(line) : null;
      const marks = head && chatViewTableCells(lines[i + 1]).map(align);
      if (!marks?.length || marks.length !== head.length || marks.includes(null)) {
        held.push(line);
        continue;
      }
      open();
      const row = (tag, cells) => `<tr>${marks.map((mark, n) => `<${tag}${tag === 'th' ? ' scope="col"' : ''}${mark ? ` class="gc-${mark}"` : ''}>${chatViewInline(cells[n] ?? '')}</${tag}>`).join('')}</tr>`;
      const header = row('th', head), rows = [];
      for (i++; lines[i + 1]?.trim() && lines[i + 1].includes('|') && !/^\s*```/.test(lines[i + 1]);) rows.push(row('td', chatViewTableCells(lines[++i])));
      out.push(`<div class="gc-table-wrap" role="region" aria-label="Table" tabindex="0"><table><thead>${header}</thead>${rows.length ? `<tbody>${rows.join('')}</tbody>` : ''}</table></div>`);
    }
  }
  open();
  return out.join('');
}

// ---- links, files and references
function chatViewReferenceTarget(href) {
  const safe = safeLinkUrl(href);
  if (!safe) return null;
  const url = new URL(safe, location.origin);
  const viewer = url.origin === location.origin && ['/files/view', '/tables/view'].includes(url.pathname);
  const path = viewer ? url.searchParams.get('path') || '' : url.pathname;
  const image = /\.(?:png|jpe?g|gif|webp)$/i.test(path);
  return {url, viewer, image, kind: image ? 'Image' : !viewer ? 'Web page' : url.pathname === '/tables/view' ? 'Table' : 'File', path};
}
function chatViewFileKind(name) {
  const ext = /\.([a-z0-9]+)$/i.exec(name)?.[1].toLowerCase() || '';
  const found = [['image', 'Image', /^(png|jpe?g|gif|webp|svg|avif|heic|bmp|tiff?)$/], ['pdf', 'PDF', /^pdf$/], ['sheet', 'Spreadsheet', /^(csv|tsv|xlsx?|ods)$/],
    ['video', 'Video', /^(mp4|mov|webm|m4v|avi|mkv)$/], ['audio', 'Audio', /^(mp3|wav|m4a|ogg|flac|aac)$/], ['archive', 'Archive', /^(zip|gz|tgz|tar|7z|rar|bz2|xz)$/],
    ['code', 'HTML', /^html?$/], ['code', 'Code', /^(js|jsx|ts|tsx|py|rb|go|rs|java|c|cpp|h|sh|css|jsonl?|ya?ml|toml|xml|sql)$/],
    ['document', ext === 'md' ? 'Markdown' : ext === 'txt' ? 'Text' : 'Document', /^(md|txt|docx?|odt|rtf|pages)$/]].find(([, , types]) => types.test(ext));
  return found ? [found[0], found[1]] : ['file', 'File'];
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
// cards for a body's links, or null; nothing is requested until one is opened
function chatViewReferenceChips(body, {includeExternalLinks = true} = {}) {
  const make = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const chips = make('div', 'gchat-references'), seen = new Set();
  let rows = null; // the flat list being filled
  for (const link of body.querySelectorAll('a.safe-link')) {
    if (link.classList.contains('safe-image-link') || link.dataset.tableReference !== undefined) continue;
    const target = chatViewReferenceTarget(link.href);
    if (!target || (!includeExternalLinks && !target.viewer) || seen.has(target.url.href)) continue;
    const {url, viewer, image, path} = target, label = link.textContent;
    seen.add(url.href);
    const file = image || (viewer && url.pathname === '/files/view'), preview = viewer || image, chip = viewer && !file;
    const card = make(preview ? 'button' : 'a', chip ? 'gchat-reference' : `gchat-ref-row${file ? ' gchat-file-reference' : ''}`);
    if (preview) {
      card.type = 'button';
      card.dataset.previewHref = url.href;
      card.dataset.previewTitle = label;
    } else Object.assign(card, {href: url.href, target: '_blank', rel: 'noopener noreferrer'});
    card.setAttribute('aria-label', preview ? `Preview ${label}` : `Open ${label} in a new tab`);
    if (chip) {
      rows = null;
      card.append(make('span', '', label), make('small', '', target.kind));
      chips.append(card);
      continue;
    }
    if (!rows) {
      const group = make('div', 'gchat-ref-group gchat-ref-group-inline');
      group.setAttribute('role', 'group');
      group.setAttribute('aria-label', 'File and website references');
      group.append(rows = make('div', 'gchat-ref-rows'));
      chips.append(group);
    }
    let detail = url.hostname;
    if (file) {
      const [kind, name] = chatViewFileKind(path), icon = make('span', 'gchat-ref-row-icon');
      icon.setAttribute('aria-hidden', 'true');
      icon.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">${CHAT_VIEW_FILE_ICONS[kind] || CHAT_VIEW_FILE_ICONS.file}</svg>`;
      card.append(icon);
      card.dataset.fileKind = kind;
      detail = name;
    }
    card.append(make('span', 'gchat-ref-row-title', label), make('span', `gchat-ref-row-meta${file ? '' : ' gchat-ref-row-host'}`, detail));
    rows.append(card);
  }
  return chips.childElementCount ? chips : null;
}
// The route that reads a reference, or null when its project cannot be resolved.
// `anyId`: chatViewReferenceKey also matches an id that is not a string
function chatViewReferenceScope(ref, anyId) {
  // a table named by its id alone is read at the root, which finds the table's project
  if (!Object.hasOwn(ref || {}, 'project_id')) return ref?.type === 'table' && ref.id && !ref.project_slug ? {key: 'located', path: '/root'} : null;
  const id = ref.project_id;
  if (id === null) return ref.project_slug ? null : {key: 'global', path: '/root'};
  if (!anyId && (typeof id !== 'string' || !id)) return null;
  const project = (typeof state !== 'undefined' ? state.projects || [] : []).find(item => item.id === id || item.project_id === id);
  if (!project?.slug || (ref.project_slug && ref.project_slug !== project.slug)) return null;
  return {key: id, path: `/project/${encodeURIComponent(project.slug)}`};
}
function chatViewReferenceKey(ref) {
  const id = ref?.project_id, slug = ref?.project_slug;
  let scope = slug ? `slug:${slug}` : 'unresolved';
  if (id === null && Object.hasOwn(ref, 'project_id')) scope = slug ? `global:invalid:${slug}` : 'global';
  else if (id != null) scope = chatViewReferenceScope(ref, true) ? `project:${id}` : `project:${id}:invalid:${slug || ''}`;
  return JSON.stringify([ref?.type || '', scope, ref?.id ?? null]);
}
// Same-origin table viewer links become table references. A link inside a sentence also stays in it; one standing alone is removed.
function chatViewExtractTableLinks(body) {
  const refs = new Map(), links = [];
  for (const link of body.querySelectorAll('a.safe-link')) {
    let url;
    try { url = new URL(link.href, location.origin); } catch { continue; }
    if (url.origin !== location.origin || url.pathname !== '/tables/view' || url.hash) continue;
    const route = tableViewRoute(url.search);
    if (!route) continue;
    const value = {type: 'table', id: route.tableId, ...(route.projectId === undefined ? {} : {project_id: route.projectId})};
    const key = chatViewReferenceKey(value);
    links.push(link);
    if (!refs.has(key)) refs.set(key, {key: `table-link:${key}`, label: link.textContent.trim(), value});
  }
  for (const link of links) link.dataset.tableReference = '';
  const alone = links.filter(link => {
    const block = (link.closest('p, li, td, th, h1, h2, h3, h4, h5, h6, blockquote, .gc-heading, .gchat-text') || body).cloneNode(true);
    for (const own of block.querySelectorAll('[data-table-reference]')) own.remove();
    return !/[\p{L}\p{N}]/u.test(block.textContent);
  });
  for (const link of alone) link.remove();
  body.normalize();
  return [...refs.values()];
}
const CHAT_VIEW_ICONS = {
  // whole, because signoff-browser-action.test.js reads it from this file's text
  browser: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18"/></svg>',
  ...Object.fromEntries(Object.entries({
    table: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18M9 9v11m6-11v11"/>',
    task: '<rect x="4" y="4" width="16" height="17" rx="2"/><path d="M9 4.5V3h6v1.5M8 10h8m-8 4h8m-8 4h5"/>',
    project: '<rect x="3" y="7" width="18" height="14" rx="2"/><path d="M8 7V5a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2M3 12a24 24 0 0 0 18 0M10 13h4"/>',
  }).map(([name, paths]) => [name, `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths}</svg>`])),
};
const chatViewTabTarget = ref => typeof ref?.agent_id === 'string' && typeof ref.tab_id === 'string'
  && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(ref.agent_id) && /^[0-9A-F]{32}$/.test(ref.tab_id)
  ? {agentId: ref.agent_id, tabId: ref.tab_id} : null;
// One tab of an agent's browser. Its title is the page's own, untrusted, so it is only set as text.
function chatViewTabButton(ref) {
  const el = document.createElement('button');
  el.type = 'button';
  let target = null;
  const part = (className, textContent) => Object.assign(document.createElement('span'), {className}, textContent && {textContent});
  const paint = next => {
    target = chatViewTabTarget(next);
    const title = String(next.label ?? '').trim() || 'Untitled page', agent = String(next.agent_label ?? '').trim();
    el.className = 'gchat-reference gchat-tab-reference';
    el.title = agent ? `${title} — ${agent}` : title;
    el.setAttribute('aria-label', `Open tab: ${el.title}`);
    const icon = part('gchat-tab-icon');
    icon.setAttribute('aria-hidden', 'true');
    icon.innerHTML = CHAT_VIEW_ICONS.browser;
    el.replaceChildren(icon, part('gchat-tab-title', title), ...(agent ? [part('gchat-tab-agent', agent)] : []));
  };
  el.onclick = () => { if (target) Promise.resolve(window.agentBrowserOpenTab?.(target.agentId, target.tabId)).catch(() => {}); };
  paint(ref);
  return {
    el,
    // false: the caller must replace the item
    update(next) {
      if (next.available === false || !chatViewTabTarget(next)) return false;
      paint(next);
      return true;
    },
    dispose() {
      el.onclick = null;
      el.remove();
    },
  };
}

// ArrowUp recall, read from the rows on screen: only what the owner typed, never notices or relayed or agent-recorded rows.
const chatInputRecallModel = {
  // oldest first; immediate repeats are one step
  history(entries = [], pending = []) {
    const texts = [...(entries || []), ...(pending || [])]
      .filter(row => row?.speaker === 'user' && !row.collapsedSource && row.recorder !== 'agent' && !row.referenceOnly && row.partial !== true)
      .map(row => String(row.text ?? '')).filter(text => text.trim());
    return texts.filter((text, index) => text !== texts[index - 1]);
  },
  // state: null or {index, text} of the recalled message now in the composer. A null result leaves the key its ordinary meaning.
  step(state, key, value, history = []) {
    const draft = String(value ?? ''), recalled = !!state && draft === state.text, up = key === 'ArrowUp';
    if ((!up && key !== 'ArrowDown') || (!recalled && (draft !== '' || !up))) return null;
    // messages may have loaded between presses, so the recalled one is found again
    let at = history.length;
    if (recalled) at = history[state.index] === state.text ? state.index : history.lastIndexOf(state.text);
    const next = (at < 0 ? history.length : at) + (up ? -1 : 1);
    if (next < 0) return recalled ? {text: draft, state} : null;
    if (next >= history.length) return {text: '', state: null};
    return {text: history[next], state: {index: next, text: history[next]}};
  },
};

// ---- the view
// options.recordReferences groups related Task/Action references into flat rows; options.olderOnScroll replaces the older button.
function mountChatView(host, options = {}) {
  const logLabel = options.logLabel || 'Conversation', maxLength = options.maxLength || 20000, placeholder = options.placeholder || 'Message…';
  const model = {
    entries: [], pending: [],
    composer: {hidden: false, inputDisabled: false, sendDisabled: false, sendLabel: 'Send', placeholder, ariaLabel: options.composerLabel || 'Message', maxLength},
    older: {visible: false, disabled: false, label: options.olderLabel || 'Load older messages'},
    banner: {text: '', role: 'status'},
    empty: {text: '', action: null},
  };
  const nodes = new Map(), pendingNodes = new Map(); // entry or pending key -> element
  const groupNodes = new Map(); // group key -> {el, rows, key, kind, entryKeys}
  const reads = new Map(), queue = []; // reference reads
  const cleanups = [], copyTimers = new Set();
  const referenceRows = options.recordReferences === true, olderOnScroll = options.olderOnScroll === true;
  const hoverDevice = typeof matchMedia === 'function' && matchMedia('(hover: hover) and (pointer: fine)').matches;
  const states = {open: 'Open', working: 'Working', waiting: 'Waiting', done: 'Done', cancelled: 'Cancelled'};
  let disposed = false, ready = false, initial = true, atBottom = true, unseen = 0, deferBottom = false, pendingState = null, active = 0;
  // the message line shows the newer of the controller's model.banner and the view's ownLine
  let ownLine = null, ownFirst = false, closedText = '', lineShown = null, lineTimer = 0;
  let lastTop = 0; // scrollTop as last seen, so that a move down by the view itself never reads as scrolling up
  let lastState = {top: 0, atBottom: true, anchorKey: null, anchorOffset: 0};
  let liveKeys = new Set(), previewTrigger = null, composerMeasure = '', pointerOver = false, recall = null, emptySignature = '', dragDepth = 0;

  const make = (tag, className = '', text = '', attributes = {}) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    for (const name in attributes) node.setAttribute(name, attributes[name]);
    return node;
  };
  const button = (className, text, attributes) => {
    const node = make('button', className, text, attributes);
    node.type = 'button';
    return node;
  };
  const glyph = (className, html) => {
    const node = make('span', className, '', {'aria-hidden': 'true'});
    node.innerHTML = html;
    return node;
  };
  const icon = (width, paths, size = '') => `<svg ${size}viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="${width}" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths}</svg>`;
  // children already in place are not moved, so iframes and focus survive
  const arrange = (parent, children) => {
    let cursor = parent.firstChild;
    for (const child of children) {
      if (child === cursor) cursor = cursor.nextSibling;
      else parent.insertBefore(child, cursor);
    }
  };

  const root = make('div', 'chat-view');
  root.innerHTML = `<div class="gchat-banner" role="status" hidden></div>
    <div class="chat-view-feed"><div class="gchat-scroll" tabindex="-1"><button type="button" class="quiet gchat-older" hidden></button>
      <div class="gchat-log" role="log" aria-live="polite" aria-label="${esc(logLabel)}"></div>
      <div class="gchat-pending-list"></div>
      <div class="gchat-empty" hidden></div></div>
      <button type="button" class="gchat-jump" hidden>New messages ↓</button>
      <section class="gchat-preview-window" role="dialog" aria-label="Document preview" hidden>
        <header><span class="gchat-preview-title"></span><a class="gchat-preview-open" target="_blank" rel="noopener noreferrer" aria-label="Open preview in new tab">↗</a><button type="button" class="quiet" data-preview-close aria-label="Close preview">×</button></header>
        <div class="gchat-preview-content"></div>
      </section></div>`;
  const form = make('form', 'gchat-composer');
  form.innerHTML = '<textarea rows="1" autocomplete="off"></textarea><button type="submit" class="gchat-send">Send</button>';
  const attachments = make('div', 'gchat-attachments');
  attachments.hidden = true;
  form.prepend(attachments);
  const find = selector => root.querySelector(selector);
  const banner = find('.gchat-banner'), scroller = find('.gchat-scroll'), log = find('.gchat-log'), pendingHost = find('.gchat-pending-list'), emptyNote = find('.gchat-empty');
  const olderButton = find('.gchat-older'), jump = find('.gchat-jump'), preview = find('.gchat-preview-window'), previewContent = find('.gchat-preview-content');
  const input = form.querySelector('textarea'), send = form.querySelector('.gchat-send');
  let attach = null, picker = null;
  if (options.onFiles) {
    attach = button('gchat-attach quiet', '', {'aria-label': 'Attach files'});
    attach.title = 'Attach files';
    attach.innerHTML = icon(1.75, '<path d="M10 13a5 5 0 0 0 7 .1l3-3a5 5 0 0 0-7-7l-1.7 1.7M14 11a5 5 0 0 0-7-.1l-3 3a5 5 0 0 0 7 7l1.7-1.7"/>', 'width="18" height="18" ');
    picker = make('input');
    picker.type = 'file';
    picker.multiple = picker.hidden = true;
    form.insertBefore(attach, send);
    form.append(picker);
  }
  const mic = options.voiceInput !== false && typeof voiceInput !== 'undefined'
    ? voiceInput.attach({form, input, before: send, maxLength, onChange: () => { if (ready) { paintSend(); tuck(); } }, say: sayLine}) : null;
  host.append(root);
  if (options.composerHost) {
    options.composerHost.append(form);
    if (options.footer) form.before(options.footer);
  } else {
    if (options.footer) root.append(options.footer);
    root.append(form);
  }
  if (options.bannerHost) options.bannerHost.append(banner);

  const listen = (target, type, handler, config) => {
    target.addEventListener(type, handler, config);
    cleanups.push(() => target.removeEventListener(type, handler, config));
  };
  const watchSize = (callback, ...targets) => {
    if (typeof ResizeObserver !== 'function') return;
    const observer = new ResizeObserver(callback);
    for (const target of targets) observer.observe(target);
    cleanups.push(() => observer.disconnect());
  };
  const emit = (name, ...args) => { if (!disposed && ready) options[name]?.(...args); };
  if (mic) cleanups.push(() => mic.dispose());
  cleanups.push(() => {
    clearTimeout(lineTimer);
    copyTimers.forEach(clearTimeout);
    copyTimers.clear();
  });

  // ---- composer
  function resizeComposer() {
    // a tucked line is measured again when it opens
    if (disposed || form.hidden || !input.clientWidth || form.classList.contains('gchat-composer-tucked')) return;
    const signature = JSON.stringify([input.value, form.clientWidth, attachments.hidden, model.composer.sendLabel, !!mic?.wave.hidden]);
    if (signature === composerMeasure) return;
    composerMeasure = signature;
    const top = input.scrollTop;
    // measured compact first, so wrapping never oscillates between the two layouts
    form.classList.remove('gchat-composer-expanded');
    input.style.height = '0px';
    input.style.overflowY = 'hidden';
    const style = getComputedStyle(input), min = parseFloat(style.minHeight), max = parseFloat(style.maxHeight);
    form.classList.toggle('gchat-composer-expanded', input.scrollHeight > min + 1 || input.value.includes('\n'));
    const height = input.scrollHeight;
    input.style.height = Math.min(max, Math.max(min, height)) + 'px';
    input.style.overflowY = height > max ? 'auto' : 'hidden';
    input.scrollTop = document.activeElement === input && input.selectionEnd === input.value.length ? input.scrollHeight : top;
  }
  // With a mouse the text line is tucked away unless the pointer is over the chat, the composer has focus or the microphone is busy.
  // It stays open while the walkthrough highlights it, and while the conversation is still empty.
  function tuck() {
    if (disposed) return;
    const open = !hoverDevice || pointerOver || form.contains(document.activeElement) || !!mic?.busy || form.hasAttribute('data-tour-target')
      || (!!model.empty.text && !model.entries.length && !model.pending.length);
    if (form.classList.contains('gchat-composer-tucked') !== open) return;
    // a reader at the end is kept there at once, before a scroll event could count the new height as leaving it
    const height = scroller.clientHeight, end = shown() && nearBottom() && (atBottom || scroller.scrollTop > lastTop);
    form.classList.toggle('gchat-composer-tucked', !open);
    if (open) resizeComposer();
    if (end && scroller.clientHeight !== height) moveTo(scroller.scrollHeight);
  }
  if (hoverDevice) {
    // pointing at the chat puts the caret in the line, never taking it from another field or a text selection
    let hoverFocused = false;
    const typingElsewhere = () => {
      const focused = document.activeElement;
      if (focused && focused !== document.body && focused !== input && (focused.isContentEditable || focused.matches?.('input, textarea, select'))) return true;
      const selection = typeof getSelection === 'function' ? getSelection() : null;
      return !!selection && !selection.isCollapsed && String(selection).trim() !== '';
    };
    const track = event => {
      const to = event.relatedTarget;
      const over = event.type === 'pointerenter' || (to instanceof Node && (host.contains(to) || form.contains(to)));
      if (over === pointerOver) return;
      pointerOver = over;
      if (!over) {
        // a caret the pointer put there, with nothing typed, leaves with it
        if (hoverFocused && document.activeElement === input && !input.value.trim() && !mic?.busy) input.blur();
        hoverFocused = false;
      } else if (!disposed && !form.hidden && !input.disabled && document.activeElement !== input && !typingElsewhere()) {
        input.focus({preventScroll: true});
        hoverFocused = document.activeElement === input;
      }
      tuck();
    };
    listen(input, 'input', () => { hoverFocused = false; });
    for (const target of new Set([host, form])) {
      listen(target, 'pointerenter', track);
      listen(target, 'pointerleave', track);
    }
    listen(form, 'focusin', tuck);
    listen(form, 'focusout', () => setTimeout(tuck));
    listen(form, 'tourtarget', tuck);
  }
  // the recording waveform narrows the field without resizing the form
  watchSize(resizeComposer, form, ...(mic?.wave ? [mic.wave] : []));

  // ---- scrolling
  const shown = () => !disposed && root.isConnected && !root.closest('[inert]') && scroller.getClientRects().length > 0 && scroller.clientHeight > 0
    && getComputedStyle(root).visibility !== 'hidden';
  const nearBottom = () => scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 48;
  const moveTo = top => {
    scroller.scrollTop = top;
    lastTop = scroller.scrollTop;
  };
  // grouped rows too, but never a nested Signoff card's own conversation
  const entryNodes = () => [...log.querySelectorAll(':scope > .gchat-msg[data-id], :scope > .gchat-ref-group > .gchat-ref-rows > .gchat-msg[data-id]')];
  function capture() {
    const edge = scroller.getBoundingClientRect().top;
    let anchorKey = null, anchorOffset = 0;
    for (const node of entryNodes()) {
      const box = node.getBoundingClientRect();
      if (box.bottom <= edge + 1) continue;
      anchorKey = node.dataset.id;
      anchorOffset = box.top - edge;
      break;
    }
    return {top: scroller.scrollTop, atBottom: nearBottom(), anchorKey, anchorOffset};
  }
  function restoreAnchor(anchor) {
    const node = anchor?.anchorKey != null && nodes.get(anchor.anchorKey);
    if (!node?.isConnected || !node.getClientRects().length) return false;
    const delta = node.getBoundingClientRect().top - scroller.getBoundingClientRect().top - anchor.anchorOffset;
    if (delta) moveTo(scroller.scrollTop + delta);
    return true;
  }
  function toBottom() {
    moveTo(scroller.scrollHeight);
    atBottom = true;
    unseen = 0;
    paintJump();
    initial = deferBottom = false;
    pendingState = null;
  }
  // an arrow once the reader is over a screen above the end, words when something new arrived
  function paintJump() {
    const words = unseen > 1 ? `${unseen} new messages ↓` : unseen ? 'New messages ↓' : '↓';
    if (jump.textContent !== words) jump.textContent = words;
    if (unseen) jump.removeAttribute('aria-label');
    else jump.setAttribute('aria-label', 'Jump to the latest message');
    jump.hidden = atBottom || !(unseen || scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight > scroller.clientHeight);
  }
  // applies what was deferred while there was no layout
  function settle() {
    if (!shown()) return;
    const saved = pendingState;
    if (saved && (model.entries.length || saved.atBottom)) {
      pendingState = null;
      initial = deferBottom = false;
      if (saved.atBottom) toBottom();
      else if (!restoreAnchor(saved)) moveTo(saved.top || 0);
    } else if (deferBottom || (initial && !saved && model.entries.length)) toBottom();
    atBottom = nearBottom();
    paintJump();
    lastState = capture();
  }
  const askOlder = () => { if (olderOnScroll && model.older.visible && !model.older.disabled && scroller.scrollTop <= 80) emit('onOlder'); };
  listen(scroller, 'scroll', () => {
    const up = scroller.scrollTop < lastTop;
    lastTop = scroller.scrollTop;
    if (up) askOlder();
    atBottom = nearBottom();
    if (atBottom) unseen = 0;
    paintJump();
    if (shown()) lastState = capture();
    emit('onViewportChange');
  });
  // on touch devices focusing would open the keyboard over the messages
  jump.onclick = () => {
    toBottom();
    if (hoverDevice) input.focus();
    emit('onViewportChange');
  };
  olderButton.onclick = () => emit('onOlder');
  cleanups.push(() => { jump.onclick = olderButton.onclick = null; });
  if (olderOnScroll) {
    // a feed too short to scroll fires no scroll event, so wheel, touch and keys cover the top
    let dragFrom = null;
    const passive = {passive: true};
    listen(scroller, 'wheel', event => { if (event.deltaY < 0) askOlder(); }, passive);
    listen(scroller, 'touchstart', event => { dragFrom = scroller.scrollTop <= 80 && event.touches.length === 1 ? event.touches[0].clientY : null; }, passive);
    listen(scroller, 'touchmove', event => {
      if (dragFrom == null || event.touches[0].clientY - dragFrom <= 24) return;
      dragFrom = null;
      askOlder();
    }, passive);
    listen(scroller, 'touchend', () => { dragFrom = null; }, passive);
    listen(scroller, 'keydown', event => { if (event.target === scroller && ['PageUp', 'Home', 'ArrowUp'].includes(event.key)) askOlder(); });
  }
  watchSize(() => {
    if (!shown()) return;
    if (deferBottom || pendingState || initial) settle();
    else if (atBottom) moveTo(scroller.scrollHeight);
  }, scroller);

  // ---- preview of a rendered link
  const clearPreview = () => {
    previewContent.querySelectorAll('iframe').forEach(frame => { frame.src = 'about:blank'; });
    previewContent.replaceChildren();
  };
  function closePreview(restoreFocus = true) {
    clearPreview();
    preview.hidden = true;
    if (restoreFocus && previewTrigger?.isConnected) previewTrigger.focus({preventScroll: true});
    previewTrigger = null;
  }
  function openPreview(trigger, target, title) {
    if (!target) return;
    const {url, viewer, image} = target;
    if (options.onFilePreview && (image || (viewer && url.pathname === '/files/view'))) {
      closePreview(false);
      emit('onFilePreview', {href: url.href, title});
      return;
    }
    clearPreview();
    previewTrigger = trigger;
    find('.gchat-preview-title').textContent = title;
    find('.gchat-preview-open').href = url.href;
    const media = make(image ? 'img' : 'iframe');
    media.referrerPolicy = 'no-referrer';
    if (image) {
      media.alt = title;
      media.decoding = 'async';
      media.addEventListener('error', () => { if (media.isConnected) previewContent.textContent = 'This image could not be displayed.'; });
    } else {
      media.setAttribute('aria-label', `${title} preview`);
      if (!viewer) media.setAttribute('sandbox', 'allow-scripts allow-forms');
    }
    media.src = image && viewer ? `/api/root/files/image${url.search}` : url.href;
    previewContent.append(media);
    preview.hidden = false;
    find('[data-preview-close]').focus({preventScroll: true});
  }
  cleanups.push(() => closePreview(false));
  listen(preview, 'keydown', event => {
    if (event.key !== 'Escape') return;
    event.stopPropagation();
    closePreview();
  });

  // ---- reference reads: four at a time, one per key
  async function fetchReference(ref) {
    const scope = chatViewReferenceScope(ref);
    if (!scope) return {unresolved: true};
    const table = ref.type === 'table';
    const data = coreData(await post(`${scope.path}/operations/${table ? 'tables_get' : 'tasks_get'}`,
      table ? {table_id: ref.id, ...(scope.key === 'global' ? {scope: 'global'} : {})} : {task_id: ref.id}));
    const value = table ? data?.table : data?.task;
    // a table link may name its table by the short id; the answer carries the full one
    if (!value || (!(table && SAFE_LINK_SHORT_ID.test(ref.id)) && String(value.id) !== String(ref.id))) return {denied: true};
    return {data: value};
  }
  const failure = error => [401, 403, 404].includes(error?.httpStatus)
    || /^(forbidden|not_found|policy_denied|invalid_principal|operation_unavailable|unavailable)$/i.test(String(error?.code || '')) ? {denied: true} : {error: true};
  function pump() {
    while (!disposed && active < 4 && queue.length) {
      const item = queue.shift();
      active++;
      Promise.resolve().then(() => fetchReference(item.ref)).catch(failure).then(result => {
        active--;
        if (reads.get(item.key) === item) {
          item.result = result;
          for (const [element, update] of item.waiting) if (element.isConnected) update(result);
          item.waiting.clear();
        }
        pump();
      });
    }
  }
  // Returns the settled result or null; `update` is called with it while `element` is on the page.
  function readReference(ref, element, update) {
    if (!['table', 'task'].includes(ref?.type) || !ref.id || ref.unavailable || ref.available === false) return null;
    const key = chatViewReferenceKey(ref);
    let item = reads.get(key);
    if (!item) {
      reads.set(key, item = {key, ref, waiting: new Map(), result: null});
      queue.push(item);
      pump();
    }
    if (!item.result) item.waiting.set(element, update);
    else if (element.isConnected) update(item.result);
    return item.result;
  }
  function retainReads(keys) {
    for (const key of reads.keys()) if (!keys.has(key)) reads.delete(key);
    for (let i = queue.length; i--;) if (reads.get(queue[i].key) !== queue[i]) queue.splice(i, 1);
  }

  // ---- typed references, drawn under their message
  function paintReference(node, ref, result, onOpen) {
    const denied = ref.unavailable || ref.available === false || result?.denied || result?.unresolved;
    const data = result?.data, table = ref.type === 'table';
    const words = !denied && table ? String(data?.description ?? ref.description ?? '').split(/\s+/).filter(Boolean) : [];
    node.replaceChildren();
    node.className = `gchat-reference gchat-reference-block gchat-${ref.type}-reference${denied ? ' gchat-reference-unavailable' : ''}`;
    node.disabled = !!denied || typeof onOpen !== 'function';
    const face = glyph('gchat-reference-icon', CHAT_VIEW_ICONS[ref.type] || '');
    if (ref.type === 'task' && typeof taskTypeIcon === 'function') face.innerHTML = taskTypeIcon(data?.task_type || ref.task_type) || face.innerHTML;
    const content = make('span', 'gchat-reference-content');
    content.append(make('span', 'gchat-reference-title', denied ? 'Unavailable reference' : data?.title || ref.label || (table ? 'Table' : 'Record')));
    if (words.length) content.append(make('span', 'gchat-reference-detail', words.slice(0, 5).join(' ') + (words.length > 5 ? '…' : '')));
    node.append(face, content);
  }
  const ball = state => {
    const dot = make('span', `ball agfocus-task-state gchat-task-state${state && Object.hasOwn(states, state) ? ` ${state}` : ''}`, '', {'aria-hidden': 'true'});
    dot.append(make('span', 'core'));
    return dot;
  };
  function unavailableChip(ref) {
    const chip = make('span', 'gchat-reference gchat-reference-unavailable'), known = ref.available !== false;
    if (known && ref.type === 'project') chip.append(glyph('gchat-project-icon', CHAT_VIEW_ICONS.project));
    if (known && ref.type === 'task') chip.append(ball(ref.state));
    chip.append(make('span', '', 'Unavailable reference'));
    if (known && ref.type === 'task' && ref.state) chip.append(make('small', 'gchat-reference-state-hidden', states[ref.state] || String(ref.state)));
    return chip;
  }
  function unavailable(ref) {
    const el = unavailableChip(ref);
    return {el, dispose: () => el.remove(), update: next => {
      if (next.available !== false) return false;
      el.replaceChildren(...unavailableChip(next).childNodes);
      return true;
    }};
  }
  const viewerUrl = value => {
    try {
      if (!value || /\s/.test(value)) return '';
      const {protocol, username, password, href} = new URL(value);
      return /^https?:$/.test(protocol) && !username && !password ? href : '';
    } catch { return ''; }
  };
  // expanding only changes classes, so the same iframe lives on
  function browserCard(ref, url) {
    const el = make('div', 'gchat-browser-slot');
    el.innerHTML = `<section class="gchat-browser"><header>${CHAT_VIEW_ICONS.browser}<span class="gchat-browser-name"></span>
    <button type="button" class="quiet gchat-browser-expand" aria-label="Expand browser" aria-expanded="false">↗</button></header>
    <div class="gchat-browser-page"></div></section>`;
    const card = el.firstElementChild, name = card.querySelector('.gchat-browser-name'), expand = card.querySelector('button'), page = card.querySelector('.gchat-browser-page');
    const frame = make('iframe', 'gchat-browser-frame', '', {allow: 'clipboard-read; clipboard-write; fullscreen'});
    frame.referrerPolicy = 'no-referrer';
    frame.src = url;
    page.append(frame);
    let display = null; // [width, height] of the remote screen, fitted without cropping
    const fit = () => {
      if (!display) {
        frame.style.width = frame.style.height = '';
        return;
      }
      const box = page.getBoundingClientRect(), [width, height] = display, scale = Math.min(box.width / width, box.height / height);
      frame.style.width = `${Math.floor(width * scale)}px`;
      frame.style.height = `${Math.floor(height * scale)}px`;
    };
    const update = next => {
      const size = [next.width, next.height];
      display = size.every(side => Number.isSafeInteger(side) && side > 0 && side <= 32768) ? size : null;
      page.classList.toggle('is-fitted', !!display);
      fit();
      const title = `${next.label || 'Browser'} browser`;
      name.textContent = next.label || 'Browser';
      frame.setAttribute('aria-label', title);
      card.setAttribute('aria-label', title);
      return true;
    };
    const expanded = () => card.classList.contains('is-expanded');
    const toggle = open => {
      if (expanded() === open) return;
      el.style.height = open ? `${el.offsetHeight}px` : '';
      card.classList.toggle('is-expanded', open);
      expand.textContent = open ? '×' : '↗';
      expand.setAttribute('aria-label', open ? 'Close browser' : 'Expand browser');
      expand.setAttribute('aria-expanded', String(open));
      if (open) card.setAttribute('role', 'dialog');
      else card.removeAttribute('role');
      expand.focus({preventScroll: true});
    };
    const onClick = () => toggle(!expanded());
    const onKey = event => {
      if (event.key !== 'Escape' || !expanded()) return;
      event.preventDefault();
      event.stopPropagation();
      toggle(false);
    };
    expand.addEventListener('click', onClick);
    card.addEventListener('keydown', onKey);
    const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(fit) : null;
    observer?.observe(page);
    update(ref);
    return {el, live: true, holds: () => expanded() || card.contains(document.activeElement), update, dispose: () => {
      observer?.disconnect();
      expand.removeEventListener('click', onClick);
      card.removeEventListener('keydown', onKey);
      frame.src = 'about:blank';
      frame.remove();
      el.remove();
    }};
  }
  // a browser outside the last rows: one line, no iframe, no connection, until clicked
  function browserChip(ref, onOpen) {
    const el = button('gchat-reference gchat-tab-reference gchat-browser-chip');
    const update = next => {
      const title = String(next.label ?? '').trim() || 'Browser';
      el.title = title;
      el.setAttribute('aria-label', `Open ${title} browser`);
      el.replaceChildren(glyph('gchat-tab-icon', CHAT_VIEW_ICONS.browser), make('span', 'gchat-tab-title', title));
      return true;
    };
    update(ref);
    el.onclick = onOpen;
    return {el, live: false, update, dispose: () => {
      el.onclick = null;
      el.remove();
    }};
  }
  // Returns {el, update(next) -> false to be replaced, dispose()}.
  function mountTyped(ref, typedHost, entryKey, live, onBrowserOpen) {
    if (ref.available === false || ref.unavailable) return unavailable(ref);
    if (['table', 'task', 'project'].includes(ref.type)) {
      const opener = ref.type === 'task' && options.onTask !== undefined ? options.onTask : options.onReference;
      const el = make(typeof opener === 'function' ? 'button' : 'span');
      let current;
      const update = next => {
        current = next;
        const key = chatViewReferenceKey(next);
        const paint = result => { if (chatViewReferenceKey(current) === key) paintReference(el, current, result, opener); };
        paint(readReference(next, el, paint));
        return true;
      };
      if (typeof opener === 'function') {
        el.type = 'button';
        el.onclick = () => openRef(opener, current, entryKey);
      }
      update(ref);
      return {el, update, dispose: () => el.remove()};
    }
    if (ref.type === 'delta') {
      const el = button('gchat-reference', ref.label || 'Change');
      el.onclick = () => window.overseerOpenDelta?.(ref.id);
      return {el, update: next => {
        el.textContent = next.label || 'Change';
        return true;
      }, dispose: () => el.remove()};
    }
    const url = ref.type === 'browser' && viewerUrl(ref.viewer_url);
    if (url) return live ? browserCard(ref, url) : browserChip(ref, onBrowserOpen);
    if (ref.type === 'tab' && chatViewTabTarget(ref)) return chatViewTabButton(ref);
    if (ref.type === 'signoff' && options.mountSignoff) {
      const el = make('div', 'gchat-signoff-reference');
      typedHost.append(el);
      const mounted = options.mountSignoff(ref, el);
      if (mounted) return {el, update: () => true, dispose: () => {
        try { if (mounted.dispose) mounted.dispose(); else mounted(); } finally { el.remove(); }
      }};
      el.remove();
    }
    return unavailable(ref);
  }
  const typedSignature = ref => JSON.stringify([ref.type, ref.project_id || null, ref.id, ref.available !== false, ref.label, ref.state, ref.viewer_url, ref.project_slug || null,
    ref.width, ref.height, ref.role, ref.presentation, ref.agent_id, ref.tab_id, ref.agent_label, ref.type === 'task' || ref.type === 'table' ? ref : null]);
  function disposeTyped(node) {
    node._typed?.forEach(item => item.dispose());
    node._typedHost?.remove();
    node._typedHost = node._typed = null;
  }
  // typed references have their own host, so their iframes survive repaints of the rest of the message
  function paintTyped(node, entry) {
    // agent references are retired
    const refs = ((entry.referenceOnly || (entry.speaker === 'agent' && entry.partial !== true)) && entry.typedReferences || []).filter(ref => ref.type !== 'agent');
    if (!refs.length) return disposeTyped(node);
    if (!node._typedHost) {
      node._typedHost = make('div', 'gchat-typed');
      node._typed = new Map();
      node._typedGroups = new Map();
      node.append(node._typedHost);
    }
    const next = new Map(), slots = [], boxes = new Map(), runs = [];
    let rows = null; // members of the open run of consecutive attachments
    for (const ref of refs) {
      const key = `${ref.type}:${ref.project_id || ''}:${ref.id}`;
      if (next.has(key)) continue;
      const signature = typedSignature(ref), available = ref.available !== false, browser = ref.type === 'browser';
      const route = JSON.stringify([ref.type, ref.project_id || null, ref.project_slug || null, browser ? ref.viewer_url : null]);
      let item = node._typed.get(key);
      // only browsers of the last rows are live, plus any the reader opened, expanded or focused
      const live = !browser || !available || liveKeys.has(entry.key) || !!node._opened?.has(key) || !!(item?.live && item.holds?.());
      if (item && (item.available !== available || item.route !== route || (browser && item.live !== undefined && item.live !== live)
        || (item.signature !== signature && !item.update?.(ref)))) {
        item.dispose();
        item = null;
      }
      if (!item) {
        item = mountTyped(ref, node._typedHost, entry.key, live, () => {
          (node._opened ||= new Set()).add(key);
          if (node._entry) paintTyped(node, node._entry);
        });
        item.available = available;
        item.route = route;
      }
      item.signature = signature;
      next.set(key, item);
      if (!available || (ref.type !== 'table' && ref.type !== 'task')) {
        rows = null;
        slots.push(item.el);
        continue;
      }
      if (!rows) {
        const box = node._typedGroups.get(key) || make('div', 'gchat-attachment', '', {role: 'group', 'aria-label': 'Table and record references'});
        boxes.set(key, box);
        slots.push(box);
        runs.push([box, rows = []]);
      }
      rows.push(item.el);
    }
    for (const [key, item] of node._typed) if (!next.has(key)) item.dispose();
    node._typed = next;
    for (const [box, members] of runs) arrange(box, members);
    for (const [key, box] of node._typedGroups) if (!boxes.has(key)) box.remove();
    node._typedGroups = boxes;
    arrange(node._typedHost, slots);
  }
  // a row that only moved into or out of the live window keeps its signature
  function refreshBrowserModes() {
    for (const entry of model.entries) {
      const node = nodes.get(entry.key), wanted = liveKeys.has(entry.key);
      if (node?._entry && [...node._typed || []].some(([key, item]) => item.live !== undefined && item.live !== (wanted || !!node._opened?.has(key)))) paintTyped(node, node._entry);
    }
  }

  // ---- links in a body, and record-thread rows
  const rowGroup = label => {
    const el = make('div', 'gchat-ref-group gchat-ref-group-inline', '', {role: 'group', 'aria-label': label}), rows = make('div', 'gchat-ref-rows');
    el.append(rows);
    return [el, rows];
  };
  // the owner's words: local links only, and copied downloads leave the text
  function ownerReferences(body) {
    const chips = chatViewReferenceChips(body, {includeExternalLinks: false});
    let removed = false;
    for (const link of body.querySelectorAll('a.safe-link')) {
      const target = chatViewReferenceTarget(link.href);
      if (!target?.viewer || !/(?:^|\/)agents\/[^/]+\/downloads\//.test(target.url.searchParams.get('path') || '')) continue;
      link.remove();
      removed = true;
    }
    if (removed) {
      const text = body.querySelector('.gchat-text');
      text?.normalize();
      if (text?.lastChild?.nodeType === Node.TEXT_NODE) text.lastChild.textContent = text.lastChild.textContent.trimEnd();
      if (!body.textContent.trim()) body.hidden = true;
    }
    return chips;
  }
  // a related Task or Action as one flat row
  function referenceRow(tag, kind, label, state, available, refKey) {
    const task = kind === 'task', row = make(tag, `gchat-ref-row gchat-ref-row-${kind}${available ? '' : ' gchat-ref-row-unavailable'}`);
    const stateText = !available || !state ? '' : state === 'withdrawn' ? 'Withdrawn' : states[state] || String(state);
    row.append(task && available ? ball(state) : glyph('gchat-ref-row-icon', task ? '' : icon(1.75, '<path d="M22 12h-2.48a2 2 0 0 0-1.93 1.46l-2.35 8.36a.25.25 0 0 1-.48 0L9.24 2.18a.25.25 0 0 0-.48 0l-2.35 8.36A2 2 0 0 1 4.49 12H2"/>')));
    row.append(make('span', 'gchat-ref-row-title', label || (task ? 'Task' : 'Action')));
    if (!task) row.append(make('span', 'gchat-ref-row-meta', ['Action', available ? stateText : 'Unavailable'].filter(Boolean).join(' · ')));
    else if (stateText || !available) row.append(make('small', 'gchat-reference-state-hidden', stateText || 'Unavailable reference'));
    if (tag === 'button') {
      row.type = 'button';
      row.disabled = !available;
      if (refKey != null) row.dataset.refKey = refKey;
    }
    return row;
  }
  function paintReferenceEntry(node, entry) {
    if (entry.referenceRow === 'action') {
      const ref = entry.references?.[0];
      if (!ref) return node.append(referenceRow('div', 'action', entry.title || 'Action', '', false));
      const value = ref.value || {};
      return node.append(referenceRow('button', 'action', ref.label || value.label, value.state, !ref.disabled && value.unavailable !== true, ref.key));
    }
    const ref = entry.typedReferences?.[0] || {}, available = ref.type === 'task' && ref.available !== false;
    const row = referenceRow('button', 'task', ref.label, ref.state, available);
    const opener = options.onTask === undefined ? options.onReference : options.onTask;
    if (available && typeof opener === 'function') row.onclick = () => openRef(opener, ref, entry.key);
    node.append(row);
  }
  // related Tasks share a flat list; consecutive activity and Action rows fold under their count
  function groupNode({key, kind, entries}) {
    let item = groupNodes.get(key);
    const actions = kind === 'actions';
    if (!item) {
      const el = make(actions ? 'details' : 'div', `gchat-ref-group ${actions ? 'gchat-action-group' : 'gchat-ref-group-related'}`);
      if (actions) {
        const summary = make('summary');
        summary.innerHTML = '<span class="gchat-marker"></span><span class="gchat-action-chevron" aria-hidden="true">›</span>';
        el.append(summary);
      }
      el.setAttribute('role', 'group');
      const rows = make('div', 'gchat-ref-rows');
      el.append(rows);
      groupNodes.set(key, item = {el, rows, key});
    }
    item.kind = kind;
    item.entryKeys = new Set(entries.map(entry => entry.key));
    const count = `${entries.length} ${entries.length === 1 ? 'action' : 'actions'}`, title = String(options.sourceTitle || '').trim() || 'Related work';
    if (actions) item.el.querySelector('.gchat-marker').textContent = count;
    item.el.setAttribute('aria-label', actions ? count : title === 'Related work' ? title : `Related work in ${title}`);
    return item;
  }
  // groups keep the given order, and any other entry ends a run
  function layoutEntries(entries) {
    const items = [], groups = [], used = new Set();
    let run = null;
    for (const entry of entries) {
      const row = referenceRows && entry.referenceOnly && entry.referenceRow;
      const kind = entry.activity || row === 'action' ? 'actions' : row ? 'related' : null;
      if (!kind) {
        run = null;
        items.push({entry});
        continue;
      }
      if (run?.kind !== kind) {
        run = {key: `${options.sourceKey || ''}|${kind}:${entry.key}`, kind, entries: []};
        groups.push(run);
        items.push({group: run});
      }
      run.entries.push(entry);
    }
    // a grown run keeps its container (and stays open); of a split run only one part does
    for (const group of groups) {
      const match = (!used.has(group.key) && groupNodes.get(group.key))
        || [...groupNodes.values()].find(item => item.kind === group.kind && !used.has(item.key) && group.entries.some(entry => item.entryKeys?.has(entry.key)));
      if (match) group.key = match.key;
      if (used.has(group.key)) group.key += `|split:${group.entries[0].key}`;
      used.add(group.key);
    }
    return {items, groups};
  }
  function referenceButtons(entry, node, refs = make('div'), linked = []) {
    refs.className = 'gchat-references';
    const taken = new Set((entry.typedReferences || []).filter(ref => ref?.type === 'table' || (entry.referenceOnly && ref?.type === 'task')).map(chatViewReferenceKey));
    const readable = ref => ['table', 'task'].includes(ref?.value?.type);
    const list = [...(entry.references || []), ...linked].filter(ref => {
      if (!readable(ref)) return true;
      const key = chatViewReferenceKey(ref.value);
      if (taken.has(key)) return false;
      taken.add(key);
      return true;
    });
    node._referenceByKey = new Map(list.map(ref => [ref.key, ref]));
    let rows = null;
    for (const ref of list) {
      const type = ref.value?.type;
      if (referenceRows && !entry.referenceOnly && (type === 'task' || type === 'action')) {
        if (!rows) {
          const [el, inner] = rowGroup('Related work');
          refs.append(el);
          rows = inner;
        }
        rows.append(referenceRow('button', type, ref.label, ref.value.state, !ref.disabled && ref.value.unavailable !== true, ref.key));
        continue;
      }
      rows = null;
      const control = button();
      control.dataset.refKey = ref.key;
      control.disabled = !!ref.disabled;
      if (readable(ref)) {
        const onOpen = entry.referenceOnly ? null : options.onReference, wanted = chatViewReferenceKey(ref.value);
        const paint = result => {
          const value = node._referenceByKey?.get(ref.key)?.value;
          if (!value || chatViewReferenceKey(value) !== wanted) return;
          paintReference(control, {...value, label: value.label || ref.label}, ref.disabled ? {unresolved: true} : result, onOpen);
          control.dataset.refKey = ref.key;
        };
        paint(ref.disabled ? {unresolved: true} : readReference(ref.value, control, paint));
      } else {
        control.className = 'gchat-reference quiet';
        control.append(make('span', '', ref.label || ''));
      }
      refs.append(control);
    }
    return refs;
  }

  // ---- messages
  const authorHtml = ({author, showAuthor, showAuthorName}) => author && showAuthor !== false
    ? `<div class="gchat-author">${author.avatarHtml ? `<span class="gchat-avatar" aria-hidden="true">${author.avatarHtml}</span>` : ''}<small class="gchat-author-name${showAuthorName === false ? ' gchat-author-name-hidden' : ''}">${esc(author.name || '')}</small></div>` : '';
  // glyphHtml is the locally generated agent glyph, never server markup
  const markerHtml = notice => {
    if (notice?.activity) {
      const {nudgeCount, recipients = []} = notice.activity;
      const nudge = nudgeCount ? `${nudgeCount > 1 ? `${nudgeCount}× ` : ''}inbox nudge` : '';
      const robot = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true" focusable="false"><rect x="4" y="6" width="16" height="13" rx="4"/><path d="M12 3v3M8 12h.01M16 12h.01M9 16h6"/></svg>';
      const faces = recipients.map(bot => `<span class="gchat-activity-recipient" role="img" aria-label="${esc(bot.name)}">${bot.glyphHtml || robot}</span>`).join('');
      return `<span class="gchat-marker gchat-compact-activity">${nudge ? `<span>${esc(nudge)}</span>` : ''}${nudge && recipients.length ? ' <span>·</span> ' : ''}${recipients.length ? `<span>messaged</span>${faces}` : ''}</span>`;
    }
    if (!notice?.label) return '';
    const bots = notice.agentMessage?.recipients;
    if (!bots) return `<span class="gchat-marker">${esc(notice.label)}</span>`;
    const names = `${notice.label} ${bots.map(bot => bot.name).join(', ')}, ${bots.length} ${bots.length === 1 ? 'Bot' : 'Bots'}`;
    const faces = bots.map(bot => `<span class="gchat-recipient" role="img" title="${esc(bot.name)}" aria-label="${esc(bot.name)}">${bot.glyphHtml || ''}</span>`).join('');
    return `<span class="gchat-marker gchat-agent-message" role="group" aria-label="${esc(names)}">${esc(notice.label)}<span class="gchat-recipients">${faces}</span>${bots.length > 1 ? `${bots.length} Bots` : ''}</span>`;
  };
  const telegramHtml = text => `<details class="gchat-body gchat-telegram"><summary><svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M21.4 3.6 18.1 20c-.2 1.2-.9 1.5-1.8.9l-5-3.7-2.4 2.3c-.3.3-.5.5-1 .5l.4-5.1L17.6 6.5c.4-.4-.1-.6-.6-.3L5.5 13.4.6 11.9c-1.1-.4-1.1-1.1.2-1.6L20 2.9c.9-.3 1.7.2 1.4.7Z"/></svg><span>Telegram</span></summary><span class="gchat-text">${esc(text)}</span></details>`;
  function addCopyButton(node, text, timestamp, markerOnly) {
    const body = node.querySelector('.gchat-body');
    if (!body || body.hidden || markerOnly || !String(text || '').trim()) return;
    const row = make('div', 'gchat-bubble-row'), copy = button('gchat-copy', '', {'aria-label': 'Copy message'});
    body.before(row);
    copy.innerHTML = icon(1.6, '<rect x="8" y="8" width="12" height="13" rx="2"/><path d="M16 8V5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v10a2 2 0 0 0 2 2h3"/>');
    // CSS shows the exact time beside the button
    const at = new Date(timestamp || NaN);
    if (Number.isFinite(at.getTime())) copy.dataset.when = CHAT_VIEW_EXACT_TIME.format(at);
    row.append(body, copy);
  }
  // a clock above the first message of an hour, a day line where the date changes
  function paintTimestamps() {
    const now = new Date(), yesterday = new Date(now);
    yesterday.setDate(now.getDate() - 1);
    const agentOf = entry => entry && (entry.speaker || 'agent') === 'agent' ? JSON.stringify([entry.author?.id || entry.author?.name || '', entry.author?.avatarHtml || '']) : '';
    let day = '', shownAt = NaN, previous = NaN, previousEntry = null;
    for (const entry of model.entries) {
      if (entry.referenceOnly || entry.activity) {
        previousEntry = null;
        continue;
      }
      const date = new Date(entry.timestamp || NaN), at = date.getTime(), known = Number.isFinite(at), today = known && date.toDateString();
      const newDay = known && today !== day;
      const show = known && (newDay || !Number.isFinite(shownAt) || at < previous || at - shownAt >= 3600000);
      const node = nodes.get(entry.key), agent = agentOf(entry);
      node.classList.toggle('gchat-continuation', !!agent && agent === agentOf(previousEntry) && known && Number.isFinite(previous) && !show);
      const dayLabel = !(show && newDay) ? '' : today === now.toDateString() ? 'Today' : today === yesterday.toDateString() ? 'Yesterday'
        : new Intl.DateTimeFormat(undefined, {weekday: 'long', month: 'long', day: 'numeric', ...(date.getFullYear() === now.getFullYear() ? {} : {year: 'numeric'})}).format(date);
      const time = node.querySelector(':scope > .gchat-time'), dayLine = node.querySelector(':scope > .gchat-day');
      if ((time?.getAttribute('datetime') ?? null) !== (show ? date.toISOString() : null) || (dayLine?.textContent || '') !== dayLabel) {
        time?.remove();
        dayLine?.remove();
        if (show) {
          const full = esc(CHAT_VIEW_FULL_TIME.format(date));
          node.insertAdjacentHTML('afterbegin', `${dayLabel ? `<div class="gchat-day">${esc(dayLabel)}</div>` : ''}<time class="gchat-time" datetime="${date.toISOString()}" title="${full}" aria-label="${full}">${esc(CHAT_VIEW_TIME.format(date))}</time>`);
        }
      }
      if (newDay) day = today;
      if (show || !known) shownAt = at;
      previous = at;
      previousEntry = entry;
    }
  }
  const keepOnlyChildren = (node, kept) => { for (const child of [...node.childNodes]) if (child !== kept) child.remove(); };
  function paintEntry(entry) {
    let node = nodes.get(entry.key);
    if (!node) nodes.set(entry.key, node = make('div'));
    const speaker = entry.speaker || 'agent', {notice} = entry;
    node.className = entry.activity ? 'gchat-msg gchat-activity-note' : entry.referenceOnly
      ? `gchat-msg gchat-reference-only${referenceRows && entry.referenceRow ? ' gchat-reference-row' : ''}`
      : `gchat-msg gchat-${speaker}${entry.recorder === 'agent' ? ' gchat-recorded-by-agent' : ''}`;
    node.classList.toggle('gchat-activity-marker', !!notice?.activity);
    node.dataset.id = entry.key;
    if (entry.position != null) node.dataset.position = String(entry.position);
    else delete node.dataset.position;
    node._entry = entry;
    // an unchanged entry keeps its chips and focus
    const signature = JSON.stringify([entry.speaker, entry.recorder, entry.text, entry.partial === true, entry.timestamp, entry.title, entry.showAuthor, entry.showAuthorName,
      entry.author?.name, entry.author?.avatarHtml, notice, entry.activity, entry.collapsedSource, entry.referenceOnly === true, entry.referenceRow,
      (entry.references || []).map(ref => [ref.key, ref.label, !!ref.disabled, ref.value?.type, ref.value?.label, ref.value?.state, ref.value?.unavailable === true]),
      (entry.typedReferences || []).map(typedSignature), (entry.actions || []).map(action => [action.key, action.label, !!action.disabled])]);
    if (node.chatSignature === signature) return node;
    node.chatSignature = signature;
    node.classList.toggle('gchat-partial', entry.partial === true);
    const system = speaker === 'notice' && notice;
    if (system && typeof notice.verified === 'boolean') node.dataset.verified = String(notice.verified);
    else delete node.dataset.verified;
    if (system && notice.inputType) node.dataset.inputType = notice.inputType;
    else delete node.dataset.inputType;
    if (entry.activity) {
      const wasOpen = !!node.querySelector('details')?.open, {preview: summary, author, dateTime, time, attribution} = entry.activity;
      disposeTyped(node);
      node.innerHTML = `<details class="task-activity-entry"><summary><span class="task-activity-preview">${esc(summary)}</span><span class="task-activity-actor">${esc(author)}</span><time class="task-activity-time" datetime="${esc(entry.timestamp || '')}" title="${esc(dateTime)}">${esc(time)}</time><span class="task-activity-chevron" aria-hidden="true">›</span></summary><div class="task-activity-detail">${attribution ? `<p class="muted">${esc(attribution)}</p>` : ''}<div class="task-activity-body">${chatViewMarkdown(entry.text)}</div></div></details>`;
      node.querySelector('details').open = wasOpen;
      const refs = referenceButtons(entry, node);
      if (refs.childElementCount) node.querySelector('.task-activity-detail').append(refs);
      return node;
    }
    if (entry.referenceOnly) {
      keepOnlyChildren(node, node._typedHost);
      if (referenceRows && entry.referenceRow) {
        disposeTyped(node);
        paintReferenceEntry(node, entry);
      } else {
        paintTyped(node, entry);
        const refs = referenceButtons(entry, node);
        if (refs.childElementCount) node.append(refs);
      }
      return node;
    }
    const title = entry.title ? `<strong class="gchat-title">${esc(entry.title)}</strong>` : '';
    const html = authorHtml(entry) + (entry.collapsedSource === 'telegram' ? telegramHtml(entry.text)
      : speaker === 'agent' || entry.recorder === 'agent' ? `<div class="gchat-body md">${title}${chatViewMarkdown(entry.text)}</div>`
      : speaker === 'notice' ? `<div class="gchat-body">${markerHtml(notice)}${notice?.markerOnly ? '' : `<span class="gchat-text">${esc(entry.text)}</span>`}</div>`
      : `<div class="gchat-body">${title}<span class="gchat-text">${renderSafeLinks(entry.text)}</span></div>`);
    if (node._typedHost) {
      keepOnlyChildren(node, node._typedHost);
      node.insertAdjacentHTML('afterbegin', html);
    } else node.innerHTML = html;
    const body = node.querySelector('.gchat-body'), linked = chatViewExtractTableLinks(body);
    const chips = speaker === 'user' ? ownerReferences(body) : speaker === 'agent' && entry.partial !== true ? chatViewReferenceChips(body) : null;
    const refs = referenceButtons(entry, node, chips || make('div'), linked);
    if (refs.childElementCount) {
      if (node._typedHost) node._typedHost.before(refs);
      else node.append(refs);
    }
    paintTyped(node, entry);
    if (entry.actions?.length) {
      const actions = make('div', 'gchat-entry-actions');
      for (const action of entry.actions) {
        const control = button('quiet', action.label || '');
        control.dataset.entryAction = action.key;
        control.disabled = !!action.disabled;
        actions.append(control);
      }
      node.append(actions);
    }
    addCopyButton(node, entry.text, entry.timestamp, notice?.markerOnly);
    return node;
  }
  const prune = (map, keys) => {
    for (const [key, node] of map) if (!keys.has(key)) {
      disposeTyped(node);
      node.remove();
      map.delete(key);
    }
  };
  function reconcileEntries(entries) {
    const {items, groups} = layoutEntries(entries), live = new Set(groups.map(group => group.key));
    for (const [key, item] of groupNodes) if (!live.has(key)) {
      item.el.remove();
      groupNodes.delete(key);
    }
    prune(nodes, new Set(entries.map(entry => entry.key)));
    arrange(log, items.map(({entry, group}) => {
      if (entry) return paintEntry(entry);
      const {el, rows} = groupNode(group);
      arrange(rows, group.entries.map(paintEntry));
      return el;
    }));
  }
  // pending receipts are normalized by the controller
  function paintPending(item) {
    let node = pendingNodes.get(item.key);
    if (!node) pendingNodes.set(item.key, node = make('div'));
    const speaker = item.speaker === 'notice' ? 'notice' : 'user';
    node.className = `gchat-msg gchat-pending gchat-${speaker}`;
    node._entry = item;
    Object.assign(node.dataset, {inputId: item.key, state: item.state || '', inputType: item.inputType || '', resendable: String(!!item.resendable)});
    const signature = JSON.stringify([item.state, item.stateLabel, item.text, item.notice?.label, !!item.resendable, item.collapsedSource, item.timestamp,
      (item.actions || []).map(action => [action.key, action.label, !!action.disabled, action.title || ''])]);
    if (node.chatSignature === signature) return node;
    node.chatSignature = signature;
    const actions = (item.actions || []).map(action => {
      const off = action.disabled ? `disabled${action.title ? ` title="${esc(action.title)}"` : ''}` : '';
      return `<button type="button" class="quiet" data-pending-action="${esc(action.key)}" data-${esc(action.key)}="${esc(item.key)}" ${off}>${esc(action.label)}</button>`;
    }).join('');
    const body = item.collapsedSource === 'telegram' ? telegramHtml(item.text)
      : `<div class="gchat-body">${markerHtml(item.notice)}${item.text ? `<span class="gchat-text">${speaker === 'user' ? renderSafeLinks(item.text) : esc(item.text)}</span>` : ''}</div>`;
    node.innerHTML = `${body}
        <span class="gchat-state" data-state="${esc(item.state || '')}">${esc(item.stateLabel || '')}</span>
        ${actions ? `<span class="gchat-pending-actions">${actions}</span>` : ''}`;
    if (speaker === 'user' && !item.collapsedSource) {
      const refs = ownerReferences(node.querySelector('.gchat-body'));
      if (refs) node.insertBefore(refs, node.querySelector('.gchat-state'));
    }
    addCopyButton(node, item.text, item.timestamp);
    return node;
  }

  // ---- fields
  function paintComposer() {
    const c = model.composer, locked = !!c.inputDisabled, why = locked ? c.disabledReason || '' : '';
    form.hidden = !!c.hidden;
    input.disabled = locked;
    mic?.setLocked(!!c.hidden || locked, c.disabledReason || '');
    if (locked) input.title = why;
    else input.removeAttribute('title');
    if (attach) {
      attach.disabled = locked || !!c.filesDisabled;
      attach.title = (locked ? why : c.filesDisabled && c.filesReason) || 'Attach files';
    }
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
    input.placeholder = c.placeholder;
    input.setAttribute('aria-label', c.ariaLabel);
    if (input.maxLength !== c.maxLength) input.maxLength = c.maxLength;
    resizeComposer();
  }
  // Send is Stop while composer.stop is set and nothing is typed, attached or being recorded
  const stopMode = () => !!model.composer.stop && !model.composer.hidden && !input.value.trim() && !(model.composer.attachments || []).length && !mic?.busy;
  function paintSend() {
    const c = model.composer, stopping = stopMode(), label = stopping ? 'Stop' : c.sendLabel;
    send.type = stopping ? 'button' : 'submit';
    send.disabled = !!(stopping ? c.stopDisabled : c.sendDisabled);
    send.title = stopping ? c.stopTitle || 'Stop' : c.sendDisabled ? (c.inputDisabled && c.disabledReason) || c.sendingReason || '' : '';
    if (!send.title) send.removeAttribute('title');
    send.classList.toggle('gchat-stop', stopping);
    if (send.dataset.label === label) return;
    send.dataset.label = label;
    send.setAttribute('aria-label', label);
    send.classList.toggle('gchat-icon-send', label === 'Send' || label === 'Stop');
    send.innerHTML = label === 'Send' ? icon(2, '<path d="M12 19V5m-7 7 7-7 7 7"/>')
      : label === 'Stop' ? '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="7" y="7" width="10" height="10" rx="2" fill="currentColor"/></svg>' : esc(label);
  }
  function paintOlder() {
    olderButton.hidden = olderOnScroll || !model.older.visible;
    olderButton.disabled = !!model.older.disabled;
    olderButton.textContent = model.older.label;
  }
  function paintEmpty() {
    const {text, action} = model.empty;
    emptyNote.hidden = !text;
    emptyNote.replaceChildren();
    if (!text) return;
    emptyNote.append(make('p', '', text));
    if (!action) return;
    const control = button('quiet', action.label || '');
    control.dataset.emptyAction = action.key;
    emptyNote.append(control);
  }

  // ---- the message line: {text, role, actions: [{label, run}], brief}
  function lineOf() {
    const theirs = model.banner.text && model.banner.text !== closedText ? model.banner : null;
    return ownFirst ? ownLine || theirs : theirs || ownLine;
  }
  function lineMark(line) { return JSON.stringify([line.text, line.role, !!line.brief, (line.actions || []).map(action => action.label)]); }
  function paintBanner() {
    const line = lineOf(), same = !!line && !!lineShown && lineMark(line) === lineMark(lineShown);
    lineShown = line;
    banner.hidden = !line;
    if (same) return; // the buttons read lineShown, so they and their focus stay
    clearTimeout(lineTimer);
    banner.replaceChildren();
    if (!line) return;
    banner.setAttribute('role', line.role || 'status');
    banner.append(make('span', 'gchat-banner-text', line.text));
    (line.actions || []).forEach((action, index) => {
      const control = button('btn-line btn-sm', action.label);
      control.onclick = () => pressLine(control, index);
      banner.append(control);
    });
    const shut = button('gchat-banner-close', '', {'aria-label': 'Close message'});
    shut.innerHTML = '<svg viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><path d="M3.5 3.5l7 7M10.5 3.5l-7 7"/></svg>';
    shut.onclick = () => {
      closeLine();
      (hoverDevice && !input.disabled && !form.hidden ? input : scroller).focus({preventScroll: true});
    };
    banner.append(shut);
    if (line.brief) waitLine();
  }
  // a brief line goes by itself, but not while pointed at or focused
  function waitLine() {
    lineTimer = setTimeout(() => { if (banner.matches(':hover, :focus-within')) waitLine(); else closeLine(); }, lineShown?.role === 'alert' ? 9000 : 6000);
  }
  // a closed controller line stays closed until the controller says something else, or nothing
  function closeLine() {
    if (lineShown && lineShown === ownLine) {
      ownLine = null;
      ownFirst = false;
    } else closedText = model.banner.text;
    paintBanner();
  }
  function pressLine(control, index) {
    const action = lineShown?.actions?.[index];
    if (!action) return;
    if (lineShown === ownLine) closeLine();
    else control.disabled = true;
    Promise.resolve().then(() => action.run()).catch(() => {}).finally(() => { control.disabled = false; });
  }
  // the view's own line, brief unless `stay`; returns a function that takes it away
  function sayLine(text, {error = false, stay = false, actions = []} = {}) {
    if (disposed || !text) return () => {};
    const mine = ownLine = {text, role: error ? 'alert' : 'status', brief: !stay, actions};
    ownFirst = true;
    lineShown = null;
    paintBanner();
    return () => {
      if (disposed || ownLine !== mine) return;
      ownLine = null;
      ownFirst = false;
      paintBanner();
    };
  }
  // an opener that fails or answers false says so here
  function openRef(opener, ref, entryKey) {
    if (disposed) return;
    const failed = () => { if (shown()) sayLine(ref?.type === 'task' ? 'Couldn’t open this task.' : 'Couldn’t open this link.', {error: true}); };
    let opening;
    try { opening = opener(ref, entryKey); } catch { return failed(); }
    Promise.resolve(opening).then(opened => { if (opened === false) failed(); }, failed);
  }

  // opts.scroll: 'auto', 'prepend', 'preserve' or 'bottom'
  function render(patch = {}, opts = {}) {
    if (disposed) return;
    const mode = opts.scroll || 'auto', visible = shown();
    const wasBottom = initial || (visible ? nearBottom() : atBottom);
    const anchor = visible && !pendingState && (mode === 'prepend' || mode === 'preserve' || (mode === 'auto' && !wasBottom)) ? capture() : null;
    const before = new Set(nodes.keys());
    let appended = 0; // new agent entries after the last one already there
    if (patch.composer) {
      Object.assign(model.composer, patch.composer);
      paintComposer();
    }
    if (patch.older) {
      Object.assign(model.older, patch.older);
      paintOlder();
    }
    if (patch.banner) {
      const next = {text: '', role: 'status', ...patch.banner};
      if (next.brief || next.text !== closedText) closedText = '';
      if (next.text && next.text !== model.banner.text) ownFirst = false;
      model.banner = next;
      paintBanner();
    }
    if (patch.empty) {
      model.empty = {text: '', action: null, ...patch.empty};
      const signature = JSON.stringify(model.empty);
      if (signature !== emptySignature) {
        emptySignature = signature;
        paintEmpty();
      }
    }
    if (patch.entries) {
      const entries = model.entries = patch.entries;
      liveKeys = new Set(entries.slice(-10).map(entry => entry.key)); // rows whose browsers stay live
      reconcileEntries(entries);
      refreshBrowserModes();
      const wanted = entries.flatMap(entry => [...(entry.references || []).filter(ref => !ref.disabled).map(ref => ref.value), ...(entry.typedReferences || [])]);
      for (const node of nodes.values()) for (const ref of node._referenceByKey?.values() || []) if (!ref.disabled) wanted.push(ref.value);
      retainReads(new Set(wanted.filter(ref => ['table', 'task'].includes(ref?.type) && !ref.unavailable && ref.available !== false).map(chatViewReferenceKey)));
      paintTimestamps();
      const last = entries.findLastIndex(entry => before.has(entry.key));
      appended = entries.filter((entry, index) => index > last && entry.speaker === 'agent').length;
    }
    if (patch.pending) {
      model.pending = patch.pending;
      prune(pendingNodes, new Set(model.pending.map(item => item.key)));
      arrange(pendingHost, model.pending.map(paintPending));
    }
    tuck();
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
  // safe-links.js stops these clicks in the document's capture phase, so this listens there too
  listen(document, 'click', event => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const link = event.target instanceof Element && event.target.closest('.gchat-body a.safe-link');
    if (!link || !root.contains(link)) return;
    const target = chatViewReferenceTarget(link.href);
    if (!target?.viewer || target.url.pathname !== '/files/view') return;
    event.preventDefault();
    openPreview(link, target, link.textContent.trim() || link.querySelector('img')?.alt || target.path.split('/').pop() || 'File');
  }, true);
  function copyMessage(control) {
    const text = control.closest('.gchat-msg')?._entry?.text;
    if (typeof text !== 'string') return;
    copyText(text).then(() => {
      if (disposed || !control.isConnected) return;
      control.setAttribute('aria-label', 'Copied');
      control.classList.add('copied');
      const timer = setTimeout(() => {
        copyTimers.delete(timer);
        control.setAttribute('aria-label', 'Copy message');
        control.classList.remove('copied');
      }, 1400);
      copyTimers.add(timer);
    }).catch(() => { sayLine('Couldn’t copy the message. Select the text and copy it yourself.', {error: true}); });
  }
  listen(root, 'click', event => {
    const hit = selector => event.target.closest(selector);
    const copy = hit('.gchat-copy');
    if (copy) return copyMessage(copy);
    const chip = hit('[data-preview-href]');
    if (chip) return openPreview(chip, chatViewReferenceTarget(chip.dataset.previewHref), chip.dataset.previewTitle);
    if (hit('[data-preview-close]')) return closePreview();
    const entryNode = hit('.gchat-msg[data-id]'), refNode = hit('[data-ref-key]');
    if (refNode && entryNode) {
      const id = refNode.dataset.refKey;
      const reference = entryNode._referenceByKey?.get(id) || entryNode._entry?.references?.find(item => item.key === id);
      let value = reference?.value;
      if (value?.type === 'table' && !Object.hasOwn(value, 'project_id') && !value.project_slug) {
        // the root read of a table named by its id alone reports its full id and project
        const data = reads.get(chatViewReferenceKey(value))?.result?.data;
        value = data && Object.hasOwn(data, 'project_id') && {...value, id: data.id, project_id: data.project_id ?? null};
      }
      if (value && !reference.disabled && !refNode.disabled && typeof options.onReference === 'function') openRef(options.onReference, value, entryNode.dataset.id);
      return;
    }
    const entryAction = hit('[data-entry-action]');
    if (entryAction && entryNode) return emit('onEntryAction', entryAction.dataset.entryAction, entryNode.dataset.id);
    const pendingAction = hit('[data-pending-action]');
    if (pendingAction) return emit('onPendingAction', pendingAction.dataset.pendingAction, pendingAction.closest('[data-input-id]')?.dataset.inputId);
    const emptyAction = hit('[data-empty-action]');
    if (emptyAction) emit('onEmptyAction', emptyAction.dataset.emptyAction);
  });
  listen(input, 'input', () => {
    if (lineShown?.brief) closeLine();
    resizeComposer();
    paintSend();
    emit('onDraft', input.value);
  });
  listen(send, 'click', () => { if (send.type === 'button' && stopMode() && !send.disabled) emit('onStop'); });
  if (picker) {
    listen(input, 'paste', event => {
      const data = event.clipboardData;
      const files = data?.files?.length ? [...data.files] : [...(data?.items || [])].filter(item => item.kind === 'file').map(item => item.getAsFile()).filter(Boolean);
      let text = data?.getData('text/plain') || '';
      // a long paste travels as a file, so the message limit cannot cut it short
      if (text.length > 4000 && !attach.disabled) {
        files.push(new File([text], 'pasted-text.txt', {type: 'text/plain'}));
        text = '';
      }
      if (!files.length) return;
      event.preventDefault();
      if (attach.disabled) return;
      if (text) {
        input.setRangeText(text, input.selectionStart, input.selectionEnd, 'end');
        resizeComposer();
        emit('onDraft', input.value);
      }
      emit('onFiles', files);
    });
    listen(attach, 'click', () => picker.click());
    listen(picker, 'change', () => {
      emit('onFiles', [...picker.files]);
      picker.value = '';
    });
    listen(attachments, 'click', event => {
      const control = event.target.closest('[data-remove-attachment]');
      if (control && !control.disabled) emit('onAttachmentRemove', control.dataset.removeAttachment);
    });
    const endDrag = () => {
      dragDepth = 0;
      root.classList.remove('gchat-file-drop');
    };
    for (const target of host.contains(form) ? [host] : [host, form]) {
      const drag = (type, handle) => listen(target, type, event => {
        if (![...(event.dataTransfer?.types || [])].includes('Files')) return;
        if (type !== 'dragleave') event.preventDefault();
        handle(event);
      });
      drag('dragenter', () => {
        dragDepth++;
        if (!attach.disabled) root.classList.add('gchat-file-drop');
      });
      drag('dragover', event => { event.dataTransfer.dropEffect = attach.disabled ? 'none' : 'copy'; });
      drag('dragleave', () => { if (--dragDepth <= 0) endDrag(); });
      drag('drop', event => {
        endDrag();
        if (!attach.disabled) emit('onFiles', [...event.dataTransfer.files]);
      });
    }
    cleanups.push(endDrag);
  }
  const touchOnly = () => typeof matchMedia === 'function' && matchMedia('(pointer: coarse)').matches && !matchMedia('(any-pointer: fine)').matches;
  listen(input, 'keydown', event => {
    // Enter sends, except with Shift or on a touch screen without a mouse; Ctrl/Meta+Enter always sends
    if (event.key !== 'Enter' || event.isComposing) return;
    if (!(event.ctrlKey || event.metaKey || (!event.shiftKey && !touchOnly()))) return;
    event.preventDefault();
    form.requestSubmit();
  });
  listen(input, 'keydown', event => {
    // a key another handler took, a modifier, an IME composition or a locked input is left alone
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
    // inputDisabled only locks editing: an enabled Send (retrying a locked draft) still goes
    if (model.composer.hidden || send.disabled) return;
    // while recording, Send means stop, transcribe and send with the draft
    if (mic?.busy) return mic.sendWhenDone(() => { if (!disposed && (input.value.trim() || (model.composer.attachments || []).length)) form.requestSubmit(); });
    emit('onSubmit', input.value);
  });

  paintComposer();
  paintOlder();
  ready = true;
  tuck();
  return {
    root,
    elements: {scroll: scroller, log, pending: pendingHost, composer: form, input, send, older: olderButton, jump, banner, empty: emptyNote},
    render,
    say: sayLine,
    setDraft(text) {
      const value = String(text ?? '');
      if (disposed || input.value === value) return;
      input.value = value;
      recall = null;
      resizeComposer();
      paintSend();
    },
    getDraft: () => input.value,
    focusComposer() { if (!disposed && !input.disabled && !form.hidden) input.focus(); },
    getScrollState() {
      if (shown()) lastState = capture();
      return {...lastState};
    },
    setScrollState(saved) {
      if (disposed || !saved) return;
      pendingState = {top: saved.top || 0, atBottom: !!saved.atBottom, anchorKey: saved.anchorKey ?? null, anchorOffset: saved.anchorOffset || 0};
      initial = deferBottom = false;
      settle();
    },
    layout() {
      if (disposed) return;
      resizeComposer();
      settle();
      emit('onViewportChange');
    },
    scrollToBottom() {
      if (disposed) return;
      if (!shown()) {
        deferBottom = true;
        return;
      }
      toBottom();
      lastState = capture();
      emit('onViewportChange');
    },
    isAtBottom: () => (shown() ? nearBottom() : atBottom),
    getVisibleKeys() {
      if (!shown()) return [];
      const edge = scroller.getBoundingClientRect();
      return entryNodes().filter(node => {
        const box = node.getBoundingClientRect();
        return box.bottom > edge.top && box.top < edge.bottom;
      }).map(node => node.dataset.id);
    },
    dispose() {
      if (disposed) return;
      disposed = true;
      cleanups.splice(0).forEach(cleanup => cleanup());
      queue.length = 0;
      reads.clear();
      nodes.forEach(disposeTyped);
      nodes.clear();
      pendingNodes.clear();
      groupNodes.clear();
      input.disabled = send.disabled = true;
      form.remove();
      banner.remove();
      root.remove();
    },
  };
}
