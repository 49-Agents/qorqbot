// Alternatives: [label](target) or ![caption](target) as groups 1-2, a bare http(s) URL as group 3.
const SAFE_LINK_RE = /!?\[((?:\\.|[^\[\]\\\n]){1,300})\]\((<[^<>\n]{1,4096}>|[^\s()<>\\]{1,4096})\)|(https?:\/\/[^\s<>"'`\\]+)/giu;
const SAFE_LINK_ESCAPE = {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'};
const safeLinkEsc = text => String(text ?? '').replace(/[&<>"']/g, char => SAFE_LINK_ESCAPE[char]);

// An absolute path under the projects root goes to the in-app reader, never to file://.
function safeFileReference(raw) {
  let path = raw;
  try { path = decodeURIComponent(raw); } catch (_) { /* a literal percent in a filename */ }
  if (!/^\/(?:[^/]+\/)*(?:projects\/.+|operations\/agents\/[^/]+\/downloads\/.+|operations\/expert-agents\/work\/.+)/.test(path)
    || /[\u0000-\u001f\u007f-\u009f\\]/u.test(path) || path.split('/').includes('..')) return null;
  return `/files/view?path=${encodeURIComponent(path)}`;
}

const SAFE_LINK_RECORD_UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// The six-character public name of any record.
const SAFE_LINK_SHORT_ID = /^[2-9a-hjkmnp-z]{6}$/i;

// A Project given by short name is dropped: the page knows UUIDs only and finds it from the table id.
function tableViewRoute(search) {
  const params = new URLSearchParams(search), keys = [...params.keys()];
  const count = name => keys.filter(key => key === name).length;
  const tableId = params.get('table_id'), projectId = params.get('project_id');
  const named = id => SAFE_LINK_RECORD_UUID.test(id || '') || SAFE_LINK_SHORT_ID.test(id || '');
  if (count('table_id') !== 1 || count('project_id') > 1 || keys.some(key => key !== 'table_id' && key !== 'project_id')
    || !named(tableId) || count('project_id') && !named(projectId)) return null;
  return SAFE_LINK_RECORD_UUID.test(projectId || '') ? {tableId, projectId} : {tableId};
}
// null without `open_task`; projectId null means Global, absent means "find the Task by id". Task ids have no fixed shape.
function openTaskRoute(search) {
  const params = new URLSearchParams(search), keys = [...params.keys()];
  if (!keys.includes('open_task')) return null;
  const count = name => keys.filter(key => key === name).length;
  const taskId = params.get('open_task'), invalid = {invalid: true};
  if (count('open_task') !== 1 || keys.some(key => !['open_task', 'scope', 'project_id'].includes(key))
    || count('scope') + count('project_id') > 1
    || !taskId.trim() || taskId.length > 200 || /[\u0000-\u001f\u007f-\u009f]/u.test(taskId)) return invalid;
  if (count('scope')) return params.get('scope') === 'global' ? {taskId, projectId: null} : invalid;
  if (!count('project_id')) return {taskId};
  const projectId = params.get('project_id');
  return SAFE_LINK_RECORD_UUID.test(projectId) ? {taskId, projectId} : invalid;
}
function openTaskHref(taskId, projectId) {
  const scope = projectId == null ? {scope: 'global'} : {project_id: String(projectId)};
  const search = `?${new URLSearchParams({open_task: String(taskId ?? ''), ...scope})}`;
  return openTaskRoute(search).invalid ? null : `/${search}#/global/agents`;
}

// http(s) with a host and no credentials, or an in-app viewer link; every other form is null.
function safeLinkUrl(raw) {
  const input = String(raw ?? ''), text = input.startsWith('<') && input.endsWith('>') ? input.slice(1, -1) : input;
  if (!text || text.length > 4096 || /[\u0000-\u001f\u007f-\u009f\\]/u.test(text)) return null;
  // a viewer link is already routed: reading it as a path would wrap it in a second one
  const file = /^\/(?:files|tables)\/view\?/.test(text) ? null : safeFileReference(text);
  if (file) return file;
  if (/\s/u.test(text)) return null;
  if (text.startsWith('/?open_task=')) {
    const [path, hash, extra] = text.split('#');
    return hash === '/global/agents' && extra === undefined && !openTaskRoute(path.slice(1)).invalid ? text : null;
  }
  if (text.startsWith('/')) return /^\/(?:files|tables)\/view\?[A-Za-z0-9_.~%=&\/+-]+$/.test(text) ? text : null;
  if (!/^https?:\/\/[^\/?#]/i.test(text)) return null;
  try {
    const url = new URL(text);
    return /^https?:$/.test(url.protocol) && url.hostname && !url.username && !url.password ? url.href : null;
  } catch (_) { return null; }
}

// Images load only from the in-app file viewer; an external picture stays a link.
function safeImageSrc(href) {
  const query = /^\/files\/view(\?[^#]*)$/.exec(href)?.[1];
  let path = null;
  try { path = query && new URLSearchParams(query).get('path'); } catch (_) { return null; }
  return /\.(?:png|jpe?g|gif|webp)$/i.test(path || '') ? `/api/root/files/image${query}` : null;
}

function renderSafeLinks(text) {
  const source = String(text ?? '');
  let html = '', done = 0;
  for (const {0: whole, 1: label, 2: target, 3: bare, index} of source.matchAll(SAFE_LINK_RE)) {
    const shown = bare ? bare.replace(/[.,;:!?)\]}]+$/, '') : label.replace(/\\([\\\[\]`*_<>])/g, '$1');
    const href = safeLinkUrl(bare ? shown : target);
    if (!href) continue;
    const image = !bare && whole.startsWith('!') && safeImageSrc(href);
    const inner = image
      ? `<img class="safe-image" src="${safeLinkEsc(image)}" alt="${safeLinkEsc(shown)}" loading="lazy" decoding="async" referrerpolicy="no-referrer">`
      : safeLinkEsc(shown);
    html += safeLinkEsc(source.slice(done, index))
      + `<a class="safe-link${image ? ' safe-image-link' : ''}" href="${safeLinkEsc(href)}" target="_blank" rel="noopener noreferrer">${inner}</a>`;
    done = index + (bare ? shown : whole).length;
  }
  return html + safeLinkEsc(source.slice(done));
}

// Markdown links only, reduced to their labels for a one-line preview.
function plainSafeLinks(text) {
  return String(text ?? '').replace(/!?\[((?:\\.|[^\[\]\\\n]){1,300})\]\((<[^<>\n]{1,4096}>|[^\s()<>\\]{1,4096})\)/gu,
    (whole, label, target) => safeLinkUrl(target) ? label.replace(/\\([\\\[\]`*_<>])/g, '$1') : whole);
}

// Capture phase: an activation on a link never reaches a row, summary or composer; the browser still follows it.
for (const type of ['click', 'auxclick', 'dblclick', 'keydown', 'keyup', 'keypress']) document.addEventListener(type, event => {
  if (type.startsWith('key') && event.key !== 'Enter' && event.key !== ' ') return;
  if (event.target instanceof Element && event.target.closest('a.safe-link')) event.stopPropagation();
}, true);

document.addEventListener('error', ({target}) => {
  if (!(target instanceof HTMLImageElement) || !target.classList.contains('safe-image')) return;
  const link = target.closest('a.safe-image-link');
  if (!link) return;
  link.classList.remove('safe-image-link');
  link.textContent = target.alt;
}, true);
