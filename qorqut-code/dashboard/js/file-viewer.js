// The standalone owner file viewer (/files/view). It reads one file through the owner-only /api/root/files
// routes and shows it; its one write is an owner's edit of a file in a project's own content folder, which goes
// through the dedicated save route. It never polls, mounts terminals or loads the dashboard. All content reaches
// the DOM through textContent, a textarea or the allowlist below, never innerHTML.
(() => {
"use strict";
const API = "/api/root/files", PAGE = 20, VIEWER = "/files/view";
const root = document.getElementById("fv"), toastBox = document.getElementById("fv-toast");
const search = location.search, query = new URLSearchParams(search);

// The Files pane embeds this same reader; its selector stays unchanged (the
// fragment is presentation only). Follow the dashboard's device appearance.
if (location.hash === '#explorer' && window.self !== window.top) {
  try {
    const parentRoot = window.parent.document.documentElement;
    const syncTheme = () => {
      const style = window.parent.getComputedStyle(parentRoot);
      for (const name of ['bg', 'surface', 'elevated', 'line', 'line-2', 'hover', 'fg', 'fg-2', 'accent', 'accent-fg', 'sans', 'mono', 'ok', 'warn', 'danger']) {
        document.documentElement.style.setProperty(`--${name}`, style.getPropertyValue(`--${name}`));
      }
      document.documentElement.style.colorScheme = parentRoot.dataset.theme === 'light' ? 'light' : 'dark';
    };
    syncTheme();
    document.body.classList.add('fv-embedded');
    const observer = new MutationObserver(syncTheme);
    observer.observe(parentRoot, {attributes:true, attributeFilter:['data-theme', 'style']});
    window.addEventListener('pagehide', () => observer.disconnect(), {once:true});
  } catch (_) { /* An unrelated embedding origin uses the standalone appearance. */ }
}

function h(tag, props, ...kids) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value == null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) node.append(kid);
  return node;
}

const ICONS = {
  link: 'M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1',
  copy: 'M9 9h11v11H9zM15 5V3H3v12h2',
  download: 'M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5',
  eye: 'M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12m13 0a3 3 0 1 0-6 0 3 3 0 0 0 6 0',
  source: 'm8 5-7 7 7 7m8-14 7 7-7 7'
};
function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  for (const [key, value] of Object.entries({viewBox:'0 0 24 24', fill:'none', stroke:'currentColor', 'stroke-width':'1.7', 'stroke-linecap':'round', 'stroke-linejoin':'round', 'aria-hidden':'true'})) svg.setAttribute(key, value);
  const path = document.createElementNS(svg.namespaceURI, 'path'); path.setAttribute('d', ICONS[name]); svg.append(path); return svg;
}
function iconButton(name, label, props = {}) {
  return h('button', {class:'fv-btn fv-icon', type:'button', title:label, 'aria-label':label, ...props}, icon(name));
}
function downloadButton(url) {
  return h('a', {class:'fv-btn fv-icon', href:url, download:'', title:'Download', 'aria-label':'Download'}, icon('download'));
}

let toastTimer = null;
function toast(text) {
  toastBox.textContent = text;
  toastBox.classList.add("on");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toastBox.classList.remove("on"), 2200);
}

const absolute = url => new URL(url, location.origin).href;

async function copyText(text, anchor, message = "Link copied") {
  try {
    if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(text); toast(message); return; }
  } catch (error) { /* fall through to the selection fallback */ }
  // The dashboard is served over plain HTTP on the private network, which is not a secure context.
  const area = h("textarea", { class: "fv-offscreen", readonly: "", "aria-hidden": "true", tabindex: "-1" });
  area.value = text;
  document.body.append(area);
  area.select();
  let copied = false;
  try { copied = document.execCommand("copy"); } catch (error) { copied = false; }
  area.remove();
  if (copied) { toast(message); return; }
  const manual = h("textarea", { class: "fv-manual", readonly: "", "aria-label": message === "Link copied" ? "Link to copy" : "Text to copy" });
  manual.value = text;
  (anchor?.closest(".fv-head") || root).append(manual);
  manual.focus();
  manual.select();
  toast("Press Ctrl+C to copy");
}

function fmtSize(bytes) {
  if (!Number.isFinite(bytes)) return "";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let value = bytes, unit = 0;
  while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
  return `${unit ? value.toFixed(value < 10 ? 1 : 0) : value} ${units[unit]}`;
}

function viewerUrl(documentId, projectId, version) {
  const params = new URLSearchParams({ document_id: documentId });
  if (projectId) params.set("project_id", projectId);
  if (version) params.set("version", String(version));
  return `${VIEWER}?${params}`;
}

async function call(action, extra, options) {
  let response;
  try { response = await fetch(`${API}/${action}${extra}`, { headers: { Accept: "application/json" }, cache: "no-store", ...options }); }
  catch (error) { const failure = new Error("The server could not be reached."); failure.code = "network"; throw failure; }
  let body = null;
  try { body = await response.json(); } catch (error) { body = null; }
  if (!response.ok || !body || body.status !== "ok") {
    const failure = new Error((body && body.error && body.error.message) || "The request failed.");
    failure.code = (body && body.error && body.error.code) || "request_failed";
    failure.status = response.status;
    throw failure;
  }
  return body.data;
}

const ERRORS = {
  not_found: ["File not found", "This file is not available. It may have moved or been deleted, or the link may point at something that is not here."],
  symlink_not_followed: ["This file cannot be opened", "Symbolic links are not followed, so this path cannot be shown."],
  not_a_regular_file: ["This is not a file", "Only regular files can be shown. Folders and special files are not opened."],
  file_unreadable: ["This file cannot be read", "The server could not read this file."],
  forbidden: ["Not available", "Only the installation owner can open files here."],
  network: ["Connection problem", "The server could not be reached. Check the connection and try again."],
};
function showError(error, retry) {
  const [title, text] = ERRORS[error.code] || ["This file cannot be shown", error.message || "The request failed."];
  document.title = `${title} · Qorqbot`;
  root.replaceChildren(h("section", { class: "fv-error", role: "alert" }, h("h2", {}, title), h("p", {}, text),
    error.code === "network" ? h("button", { class: "fv-btn", type: "button", onclick: retry }, "Try again") : null));
}

// ------------------------------------------------------------ Markdown: server HTML rebuilt through an allowlist
const MD_TAGS = new Set(["p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "blockquote", "pre", "code", "em", "strong", "s",
  "hr", "br", "table", "thead", "tbody", "tr", "th", "td", "details", "summary", "span", "a"]);
const MD_DROP = new Set(["script", "style", "template", "noscript", "iframe", "object", "embed", "svg", "math", "form", "textarea"]);

function safeHref(href) {
  try {
    const url = new URL(href, location.origin);
    if (url.origin === location.origin) return url.pathname === VIEWER && url.search ? url.pathname + url.search : null;
    return ["http:", "https:", "mailto:"].includes(url.protocol) ? url.href : null;
  } catch (error) { return null; }
}

function rebuild(target, source) {
  for (const node of source.childNodes) {
    if (node.nodeType === Node.TEXT_NODE) { target.append(document.createTextNode(node.data)); continue; }
    if (node.nodeType !== Node.ELEMENT_NODE || MD_DROP.has(node.localName)) continue;
    // An image is kept only as an embedded data image; anything else keeps its alt text and never names a resource.
    if (node.localName === "img") {
      const src = node.getAttribute("src") || "";
      if (src.startsWith("data:image/")) {
        const image = document.createElement("img");
        image.setAttribute("src", src);
        for (const name of ["alt", "title"]) { const value = node.getAttribute(name); if (value != null) image.setAttribute(name, value); }
        target.append(image);
      } else target.append(document.createTextNode(node.getAttribute("alt") || ""));
      continue;
    }
    if (!MD_TAGS.has(node.localName)) { rebuild(target, node); continue; }
    let tag = node.localName, href = null;
    if (tag === "a") { href = safeHref(node.getAttribute("href") || ""); if (!href) tag = "span"; }
    const copy = document.createElement(tag);
    if (href) { copy.setAttribute("href", href); copy.setAttribute("target", "_blank"); copy.setAttribute("rel", "noopener noreferrer"); }
    const cls = node.getAttribute("class") || "";
    if ((tag === "code" && /^language-[\w-]+$/.test(cls)) || (tag === "details" && cls === "frontmatter")) copy.className = cls;
    rebuild(copy, node);
    target.append(copy);
  }
}

function markdownNode(html) {
  const parsed = new DOMParser().parseFromString(html, "text/html");
  const article = h("article", { class: "fv-md" });
  rebuild(article, parsed.body);
  return article;
}

// ------------------------------------------------------------ Previews
function textNode(text) { return h("pre", { class: "fv-text wrap", tabindex: "0" }, text); }

function csvNode(payload) {
  const [head, ...rows] = payload.rows;
  const cells = (row, tag) => h("tr", {}, row.map(cell => h(tag, {}, cell)));
  return h("div", { class: "fv-csv", tabindex: "0", role: "region", "aria-label": "CSV preview" },
    h("table", {}, head ? h("thead", {}, cells(head, "th")) : null, h("tbody", {}, rows.map(row => cells(row, "td")))));
}

function frameNode(payload) {
  // The page runs as a real page from the server's own page route, inside a sandbox with scripts, forms, popups and dialogs but
  // no allow-same-origin and no top navigation: it has a unique origin and cannot reach this app, its session or its API.
  // A page the server cannot offer (no page URL) falls back to the inert copy: no scripts or network, local images embedded.
  const page = state.meta && state.meta.urls && state.meta.urls.page;
  if (page) return h("iframe", { class: "fv-frame", title: "HTML page", src: page, sandbox: "allow-scripts allow-forms allow-popups allow-modals", referrerpolicy: "no-referrer" });
  const frame = h("iframe", { class: "fv-frame", title: "HTML preview (scripts and network disabled)", sandbox: "", referrerpolicy: "no-referrer" });
  frame.setAttribute("srcdoc", payload.frame_prefix + (payload.rendered ?? payload.text));
  return frame;
}

// ------------------------------------------------------------ History
function diffNode(text) {
  const pre = h("pre", { class: "fv-text fv-diff", tabindex: "0" });
  // The two "--- / +++" header lines only repeat internal identifiers; the heading above names the versions.
  const lines = text.split("\n");
  for (const line of /^--- /.test(lines[0] || "") && /^\+\+\+ /.test(lines[1] || "") ? lines.slice(2) : lines) {
    const cls = /^(@@|\+\+\+|---)/.test(line) ? "hunk" : line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : "";
    pre.append(h("span", { class: cls }, line || " "));
  }
  return pre;
}

// ------------------------------------------------------------ Content editing
// Only a text, Markdown or HTML file inside a project's own content folder is editable: the server says so in the
// metadata it answers (``edit_modes``), and it carries the hash it read. The page sends that hash back with the edit,
// so a file changed since it was opened is refused instead of overwritten. A text or Markdown file is edited as a whole
// in a plain textarea, and the file's text is never rebuilt as markup. An HTML page is edited as source the same way,
// or by clicking one of its own texts in a second frame (below). A preview cut at the read limit is not the whole
// file, so it is never edited.
function editable() {
  return Boolean(state.meta && state.meta.editable && !(state.payload && state.payload.truncated));
}

function editModes() {
  return editable() && Array.isArray(state.meta.edit_modes) ? state.meta.edit_modes : [];
}

function pageTextEditable() { return editModes().includes("page_text"); }

function editButtons() {
  if (!editable() || state.editor || state.pageEdit) return [];
  if (!pageTextEditable()) {
    return [h("button", { class: "fv-btn", type: "button", title: "Edit this file", onclick: startEdit }, "Edit")];
  }
  return [
    h("button", { class: "fv-btn", type: "button", title: "Click a text on the page to change it", onclick: startPageEdit }, "Edit text"),
    h("button", { class: "fv-btn", type: "button", title: "Edit the file's source", onclick: startEdit }, "Edit source")];
}

function changed() { return Boolean(state.editor) && state.editor.value !== state.source; }

function startEdit() {
  if (!editable() || state.editor) return;
  state.source = state.payload && typeof state.payload.text === "string" ? state.payload.text : "";
  state.editFailure = null;
  state.saving = false;
  state.editor = h("textarea", { class: "fv-editor", spellcheck: "false", "aria-label": `Edit ${state.meta.name}` });
  state.editor.value = state.source;
  renderEdit();
  state.editor.focus?.();
}

function savedNotice(saved) {
  return h("div", { class: "fv-banner info", role: "status" },
    saved.unchanged ? "No changes to save"
      : saved.committed && saved.version ? `Saved as version ${saved.version}` : "Saved");
}

function renderEdit() {
  const failure = state.editFailure;
  parts.tools.hidden = true;
  parts.body.replaceChildren(h("div", { class: "fv-edit" },
    failure ? h("div", { class: "fv-banner warn", role: "alert" }, failure.message,
      failure.conflict ? h("button", { class: "fv-btn", type: "button", onclick: () => main() }, "Reload the file") : null) : null,
    h("div", { class: "fv-edit-bar" },
      h("span", { class: "fv-muted" }, "Editing · Ctrl+S or Cmd+S saves"),
      h("button", { class: "fv-btn primary", type: "button", onclick: saveEdit, disabled: state.saving }, state.saving ? "Saving…" : "Save"),
      h("button", { class: "fv-btn", type: "button", onclick: cancelEdit }, "Cancel")),
    state.editor));
}

async function saveEdit() {
  if (!state.editor || state.saving) return;
  const text = state.editor.value;
  state.saving = true;
  state.editFailure = null;
  renderEdit();
  let saved;
  try {
    saved = await call("save", "", { method: "POST", headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify({ path: state.meta.path, text, expected_sha256: state.meta.sha256 }) });
  } catch (error) {
    // The owner's text stays in the textarea whatever went wrong; a conflict also offers the file as it is now.
    const conflict = error.code === "conflict";
    state.saving = false;
    state.editFailure = { conflict, message: conflict ? "This file changed since you opened it, so nothing was saved."
      : (error.message || "The file could not be saved.") };
    renderEdit();
    return;
  }
  state.saving = false;
  state.editor = null;
  state.source = null;
  state.editFailure = null;
  await main();     // Reload the file's preview and the hash the next save is checked against.
  // A short notice, beside the notices of the file as it now is: the viewer's toast is hidden on this page.
  parts.notices.append(savedNotice(saved));
}

// Editing the text on an HTML page: the page is shown a second time in a frame only the viewer script reads. A text
// run is one stretch of character data between two tags or comments, with its character references decoded and CRLF
// read as LF, and an editable run is one with a character that is not whitespace and not inside an inert element; the
// server uses the same rule, so every edit names a run the file itself holds. The runs are taken from the page as it
// was LOADED: a run changed twice is one edit with the first old text and the last new one, and a run changed back to
// its own text is no edit at all.
const PAGE_UNEDITABLE = new Set(["script", "style", "title", "textarea", "noscript", "template"]);
// The same whitespace Python's str.isspace() accepts, so neither side offers a run of only whitespace.
const PAGE_BLANK = /^[\t\n\v\f\r \u001c-\u001f\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]*$/;

function editFrame(payload) {
  // The frame is inert exactly like the preview's copy: the page is prefixed with a policy of its own and carries no
  // scripts, forms, popups or top navigation. It also has allow-same-origin and nothing else, because the viewer
  // script must find the text node that was clicked and set its data. Without scripts the framed page itself stays
  // inert, so that shared origin gives it nothing to do; with no allow-popups and the prefix's target-only base, a
  // link in it does nothing.
  const frame = h("iframe", { class: "fv-frame", title: "HTML page (scripts and network disabled)",
    sandbox: "allow-same-origin", referrerpolicy: "no-referrer" });
  frame.setAttribute("srcdoc", (payload.frame_prefix || "") + (payload.rendered ?? payload.text ?? ""));
  return frame;
}

function pageRuns(root) {
  const runs = [];
  const walk = (node, blocked) => {
    for (const child of node.childNodes || []) {
      if (child.nodeType === 3) {
        if (blocked || PAGE_BLANK.test(child.data)) continue;
        runs.push({ node: child, old: child.data, value: child.data, occurrence: 0 });
      } else if (child.nodeType === 1) {
        walk(child, blocked || PAGE_UNEDITABLE.has(String(child.localName || "").toLowerCase()));
      }
    }
  };
  walk(root, false);
  const seen = new Map();
  for (const run of runs) {
    const count = (seen.get(run.old) || 0) + 1;
    seen.set(run.old, count);
    run.occurrence = count;
  }
  return runs;
}

function pageEdits() {
  const edit = state.pageEdit;
  if (!edit) return [];
  return edit.runs.filter(run => run.value !== run.old)
    .map(run => ({ old: run.old, occurrence: run.occurrence, new: run.value }));
}

function renderPageBar() {
  const edit = state.pageEdit;
  if (!edit) return;
  const count = pageEdits().length;
  if (edit.count) edit.count.textContent = `${count} texts changed`;
  if (edit.save) {
    edit.save.disabled = edit.saving || count === 0;
    edit.save.textContent = edit.saving ? "Saving…" : "Save";
  }
  if (edit.notices) {
    edit.notices.replaceChildren(...(edit.failure ? [h("div", { class: "fv-banner warn", role: "alert" }, edit.failure.message,
      edit.failure.conflict ? h("button", { class: "fv-btn", type: "button", onclick: () => main() }, "Reload the file") : null)] : []));
  }
}

function startPageEdit() {
  if (!pageTextEditable() || state.pageEdit || state.editor) return;
  const payload = state.payload || {};
  const frame = editFrame(payload);
  const count = h("span", { class: "fv-muted" }, "0 texts changed");
  const save = h("button", { class: "fv-btn primary", type: "button", onclick: savePageEdit, disabled: true }, "Save");
  const notices = h("div");
  const wrapper = h("div", { class: "fv-page-frame" }, frame);
  state.pageEdit = { frame, wrapper, count, save, notices, runs: [], document: null, box: null, failure: null, saving: false };
  frame.addEventListener("load", () => pageLoaded(frame));
  parts.tools.hidden = true;
  renderHead();     // No Edit button while the page is being edited.
  parts.body.replaceChildren(h("div", { class: "fv-edit fv-page-edit" }, notices,
    h("div", { class: "fv-edit-bar" }, count, save,
      h("button", { class: "fv-btn", type: "button", onclick: cancelPageEdit }, "Cancel")), wrapper));
  renderPageBar();
}

function pageLoaded(frame) {
  const edit = state.pageEdit;
  if (!edit || edit.frame !== frame) return;
  const document_ = frame.contentDocument;
  if (!document_) return;
  edit.document = document_;
  edit.runs = pageRuns(document_.documentElement);
  // The outline of a changed run lives in the framed page, whose own policy allows inline style.
  const style = document_.createElement("style");
  style.textContent = ".fv-page-changed{outline:2px solid #c9a064;outline-offset:-2px}";
  (document_.head || document_.documentElement).append(style);
  document_.addEventListener("click", event => pageClicked(event));
}

function pageClicked(event) {
  const edit = state.pageEdit;
  if (!edit || !edit.document) return;
  const run = runAtPoint(edit.runs, edit.document, event.clientX, event.clientY, event.target);
  if (!run) { closePageEditor(); return; }
  event.preventDefault();
  openPageEditor(run, event.clientX, event.clientY);
}

function runAtPoint(runs, document_, x, y, target) {
  // The text node under the pointer, and otherwise the first editable text of the element that was clicked.
  let node = null;
  if (document_.caretPositionFromPoint) {
    const place = document_.caretPositionFromPoint(x, y);
    node = place && place.offsetNode;
  } else if (document_.caretRangeFromPoint) {
    const range = document_.caretRangeFromPoint(x, y);
    node = range && range.startContainer;
  }
  const under = runs.find(run => run.node === node);
  if (under) return under;
  return target && target.nodeType === 1 ? runs.find(run => target.contains(run.node)) || null : null;
}

function openPageEditor(run, x, y) {
  const edit = state.pageEdit;
  if (!edit) return;
  const area = h("textarea", { class: "fv-page-input", spellcheck: "false", "aria-label": "Text to change" });
  area.value = run.value;
  const box = h("div", { class: "fv-page-editor", role: "dialog", "aria-label": "Change this text" },
    area,
    h("div", { class: "fv-page-editor-actions" },
      h("button", { class: "fv-btn primary", type: "button", onclick: () => changeRunText(run, area.value) }, "OK"),
      h("button", { class: "fv-btn", type: "button", onclick: closePageEditor }, "Cancel")));
  // The small editor floats over the page near the click, and stays inside the frame's own area.
  const width = edit.frame.offsetWidth || 0, height = edit.frame.offsetHeight || 0;
  box.style.left = `${Math.max(0, Math.min(x || 0, Math.max(0, width - 300)))}px`;
  box.style.top = `${Math.max(0, Math.min((y || 0) + 12, Math.max(0, height - 170)))}px`;
  closePageEditor();
  edit.box = box;
  edit.wrapper.append(box);
  area.focus();
  area.select();
}

function closePageEditor() {
  const edit = state.pageEdit;
  if (!edit || !edit.box) return;
  edit.box.remove();
  edit.box = null;
}

function changeRunText(run, text) {
  // The page shows the new text at once, its parent element is outlined while it differs from the loaded text, and the
  // edit is recorded against the text the run had when the page was loaded.
  run.value = text;
  run.node.data = text;
  const parent = run.node.parentElement;
  if (parent && parent.classList) parent.classList.toggle("fv-page-changed", text !== run.old);
  closePageEditor();
  renderPageBar();
}

async function savePageEdit() {
  const edit = state.pageEdit;
  if (!edit || edit.saving) return;
  const edits = pageEdits();
  if (!edits.length) return;
  edit.saving = true;
  edit.failure = null;
  renderPageBar();
  let saved;
  try {
    saved = await call("save", "", { method: "POST", headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify({ path: state.meta.path, expected_sha256: state.meta.sha256, edits }) });
  } catch (error) {
    // The frame and its edits stay whatever went wrong; a conflict also offers the file as it is now.
    const conflict = error.code === "conflict";
    edit.saving = false;
    edit.failure = { conflict, message: error.message || "The file could not be saved." };
    renderPageBar();
    return;
  }
  state.pageEdit = null;
  state.saving = false;
  await main();     // Reload the file's preview and the hash the next save is checked against.
  parts.notices.append(savedNotice(saved));
}

function cancelPageEdit() {
  if (!state.pageEdit) return;
  if (pageEdits().length && !window.confirm("Discard your changes to this page?")) return;
  leavePageEdit();
}

function leavePageEdit() {
  state.pageEdit = null;
  state.saving = false;
  renderHead();
  renderTools();
  renderBody();
}

function leaveEdit() {
  state.editor = null;
  state.source = null;
  state.editFailure = null;
  state.saving = false;
  renderHead();
  renderTools();
  renderBody();
}

function cancelEdit() {
  if (changed() && !window.confirm("Discard your changes to this file?")) return;
  leaveEdit();
}

function watchEditKeys() {
  document.addEventListener("keydown", event => {
    if (!state.editor || event.altKey || !(event.ctrlKey || event.metaKey) || (event.key || "").toLowerCase() !== "s") return;
    event.preventDefault();
    saveEdit();
  });
  // Closing the page or navigating away with unsaved text asks first; the browser shows its own wording.
  window.addEventListener("beforeunload", event => {
    if (!changed() && !pageEdits().length) return;
    event.preventDefault();
    event.returnValue = "Your changes are not saved.";
  });
}

// ------------------------------------------------------------ The page
const state = { meta: null, payload: null, mode: "rendered", panel: false, history: null, compare: [], diff: null, drift: null,
  editor: null, source: null, editFailure: null, saving: false, pageEdit: null };
const parts = {};

function isVersion() { return state.meta && state.meta.current === false; }
function managed() { return state.meta.managed; }
function historyQuery(extra) {
  const params = new URLSearchParams({ document_id: managed().document_id });
  if (managed().project_id) params.set("project_id", managed().project_id);
  for (const [key, value] of Object.entries(extra || {})) params.set(key, String(value));
  return `?${params}`;
}

function segment(label, pressed, onclick) {
  return iconButton(label === "Source" ? "source" : "eye", label, {"aria-pressed": String(pressed), onclick});
}

function renderHead() {
  const { meta } = state, version = isVersion();
  const copyButton = iconButton('link', version ? 'Copy version link' : 'Copy link', {onclick: event => copyText(absolute(meta.urls.copy), event.currentTarget)});
  const textCopy = state.payload && typeof state.payload.text === 'string'
    ? iconButton('copy', state.payload.truncated ? 'Copy preview' : 'Copy text', {onclick: event => copyText(state.payload.text, event.currentTarget, 'Text copied')}) : null;
  parts.head.replaceChildren(
    h("div", { class: "fv-title" }, h("h1", {}, meta.name), h("div", { class: "fv-path" }, meta.path)),
    h("div", { class: "fv-actions" }, ...editButtons(), copyButton, textCopy,
      downloadButton(meta.urls.download),
      meta.managed && meta.managed.history_available
        ? h("button", { class: "fv-btn", type: "button", "aria-pressed": String(state.panel), "aria-controls": "fv-history", onclick: toggleHistory }, "History") : null));
}

function renderNotices() {
  const { meta, payload } = state, notices = [];
  if (isVersion()) {
    notices.push(h("div", { class: "fv-banner info", role: "note" },
      `This is saved version ${meta.version.history_version}, not the current file. `,
      h("a", { class: "fv-btn", href: meta.urls.current }, "Back to current")));
  }
  if (payload && payload.truncated) {
    notices.push(h("div", { class: "fv-banner warn", role: "note" },
      `Showing the first ${fmtSize(payload.preview_bytes)} of ${fmtSize(payload.size)}. `,
      downloadButton(meta.urls.download)));
  }
  if (payload && payload.kind === "csv") {
    const cuts = [payload.rows_truncated && "rows", payload.columns_truncated && "columns", payload.cells_truncated && "long cells"].filter(Boolean);
    if (cuts.length) notices.push(h("div", { class: "fv-banner warn", role: "note" }, `The table preview is limited (${cuts.join(", ")} shortened). Download for everything.`));
  }
  if (payload && (payload.kind === "html" || payload.kind === "markdown") && payload.images && payload.images.unavailable) {
    const { unavailable, historical } = payload.images, count = unavailable === 1 ? "An image" : `${unavailable} images`;
    notices.push(h("div", { class: "fv-banner info", role: "note" }, historical
      ? `${count} in this saved version cannot be shown: saved versions do not include the page's image files.`
      : `${count} used by this page could not be shown (missing, not permitted, too large or beyond the preview limits).`));
  }
  if (payload && payload.kind === "text" && payload.csv_unparseable) notices.push(h("div", { class: "fv-banner info", role: "note" }, "This file could not be read as a table, so it is shown as text."));
  if (payload && payload.kind === "markdown" && payload.html == null) notices.push(h("div", { class: "fv-banner info", role: "note" }, "This document is too large to render, so its source is shown."));
  parts.notices.replaceChildren(...notices);
}

function renderTools() {
  const payload = state.payload, tools = [];
  if (payload) {
    if (payload.kind === "markdown" && payload.html != null) {
      tools.push(segment("Rendered", state.mode === "rendered", () => setMode("rendered")), segment("Source", state.mode === "source", () => setMode("source")));
    } else if (payload.kind === "csv") {
      tools.push(segment("Table", state.mode === "rendered", () => setMode("rendered")), segment("Source", state.mode === "source", () => setMode("source")));
    } else if (payload.kind === "html") {
      tools.push(segment("Preview", state.mode === "rendered", () => setMode("rendered")), segment("Source", state.mode === "source", () => setMode("source")));
      if (state.mode === "rendered" && !state.meta?.urls?.page && /<script\b/i.test(payload.text)) {
        tools.push(h("span", {class: "fv-muted"}, "Static preview. Download and open the HTML file to use its JavaScript features."));
      }
    }
  }
  parts.tools.replaceChildren(...tools);
  parts.tools.hidden = !tools.length;
}

function textShown() {
  const payload = state.payload;
  if (!payload || ["binary", "image", "pdf", "video"].includes(payload.kind)) return false;
  if (payload.kind === "text") return true;
  return state.mode === "source" || (payload.kind === "markdown" && payload.html == null);
}

function setMode(mode) { state.mode = mode; renderTools(); renderBody(); }

function renderBody() {
  const payload = state.payload;
  if (!payload) { parts.body.replaceChildren(h("p", { class: "fv-loading" }, "Loading…")); return; }
  if (payload.kind === "binary") {
    parts.body.replaceChildren(h("section", { class: "fv-error" }, h("h2", {}, "No preview for this file"),
      h("p", {}, "It is not text, so it is not shown here. Download it to open it elsewhere."),
      downloadButton(state.meta.urls.download)));
    return;
  }
  let node;
  // A PDF opens in the browser's own viewer (scrolling, zoom, search), served inline only for a file whose header says PDF.
  if (payload.kind === "pdf") node = h("iframe", {class: "fv-pdf", src: state.meta.urls.pdf, title: state.meta.name});
  else if (payload.kind === "image") {
    node = h("img", {class: "fv-image", src: state.meta.urls.image, alt: state.meta.name,
      onerror: () => parts.body.replaceChildren(h("p", {class: "fv-error", role: "alert"}, "This image could not be displayed."), downloadButton(state.meta.urls.download))});
  }
  else if (payload.kind === "video") {
    // Safari on a phone shows a blank box until Play unless the address names a moment to show.
    node = h("video", {class: "fv-video", src: `${state.meta.urls.video}#t=0.001`, controls: "", preload: "metadata", playsinline: "",
      onerror: () => parts.body.replaceChildren(h("p", {class: "fv-error", role: "alert"}, "This video could not be played."), downloadButton(state.meta.urls.download))});
  }
  else if (textShown()) node = textNode(payload.text);
  else if (payload.kind === "markdown") node = markdownNode(payload.html);
  else if (payload.kind === "csv") node = csvNode(payload);
  else node = frameNode(payload);
  // Both embedded document types fill the space below the reader controls.
  root.classList.toggle("fv-fill", (node.classList.contains("fv-frame") || node.classList.contains("fv-pdf")) && window.self !== window.top);
  root.classList.toggle("fv-watch", payload.kind === "video");
  root.classList.toggle("fv-framed", window.self !== window.top);
  if (window.frameElement) window.frameElement.toggleAttribute("data-native-pdf", payload.kind === "pdf");
  parts.body.replaceChildren(node);
}

// History panel: versions newest first, View, two-version compare, older pages.
async function toggleHistory() {
  state.panel = !state.panel;
  renderHead();
  if (!state.panel) { parts.panel.replaceChildren(); return; }
  renderHistory();
  parts.panel.querySelector("h2")?.focus();
  if (!state.history || state.history.error) { state.history = null; renderHistory(); await loadHistory(null); }
}

async function loadHistory(before) {
  try {
    const data = await call("history", historyQuery(before ? { before_version: before, limit: PAGE } : { limit: PAGE }));
    if (!before) { state.history = { versions: [], next: null, current: data.current_revision }; noteDrift(data); }
    state.history.versions.push(...data.versions);
    state.history.next = data.next_before_version;
    state.history.error = null;
  } catch (error) {
    state.history = state.history || { versions: [], next: null };
    state.history.error = error.message;
  }
  if (state.panel) renderHistory();
}

function noteDrift(data) {
  if (isVersion() || data.current_matches_latest == null) return;
  state.drift = !data.current_matches_latest;
  renderHead();
}

function versionRow(item, latest) {
  const number = item.history_version, viewing = isVersion() && state.meta.version.history_version === number;
  const link = viewerUrl(managed().document_id, managed().project_id, number);
  const when = sjDateTime(item.created_at);
  const checkbox = h("input", { type: "checkbox", checked: state.compare.includes(number), "aria-label": `Select version ${number} to compare`,
    onchange: event => {
      state.compare = event.target.checked ? [...state.compare, number].slice(-2) : state.compare.filter(value => value !== number);
      renderHistory();
    } });
  return h("li", {},
    h("span", { class: "ver" }, `v${number}`),
    h("span", { class: "meta" }, `${when} · ${item.author_name || item.author_id}`,
      latest || viewing ? h("small", {}, [latest ? "Latest saved version" : null, viewing ? "Viewing now" : null].filter(Boolean).join(" · ")) : null),
    h("span", { class: "fv-history-actions" },
      h("label", {}, checkbox, "Compare"),
      viewing ? null : h("a", { class: "fv-btn", href: link }, "View"),
      iconButton('link', 'Copy link', {onclick: event => copyText(absolute(link), event.currentTarget)})));
}

function renderHistory() {
  if (!state.panel) return;
  const hist = state.history, panel = h("section", { class: "fv-history", id: "fv-history", "aria-label": "Saved versions" });
  panel.append(h("h2", { tabindex: "-1" }, "Saved versions"),
    h("div", { class: "fv-muted" }, "Versions saved by Qorqbot. The file shown as current is the file on disk."));
  if (!hist) panel.append(h("p", { class: "fv-loading" }, "Loading versions…"));
  else {
    if (hist.error) panel.append(h("p", { class: "fv-muted", role: "alert" }, hist.error));
    if (!hist.versions.length && !hist.error) panel.append(h("p", { class: "fv-muted" }, "No saved versions yet."));
    panel.append(h("ol", {}, hist.versions.map((item, index) => versionRow(item, index === 0))));
    const actions = h("div", { class: "fv-history-actions" },
      h("button", { class: "fv-btn", type: "button", disabled: state.compare.length !== 2, onclick: runCompare }, "Compare selected"),
      hist.next ? h("button", { class: "fv-btn", type: "button", onclick: () => loadHistory(hist.next) }, "Older versions") : null);
    panel.append(actions);
  }
  if (state.diff) {
    const { diff } = state;
    panel.append(h("h2", {}, `Changes from version ${diff.from_version} to version ${diff.to_version}`));
    if (diff.diff_truncated) panel.append(h("div", { class: "fv-banner warn" }, "The comparison is very long and is shown only in part."));
    panel.append(diff.diff ? diffNode(diff.diff) : h("p", { class: "fv-muted" }, "These versions are identical."));
  }
  parts.panel.replaceChildren(panel);
}

async function runCompare() {
  const [from, to] = [...state.compare].sort((a, b) => a - b);
  try { state.diff = await call("history", historyQuery({ from_version: from, to_version: to })); }
  catch (error) { state.history.error = error.message; state.diff = null; }
  renderHistory();
}

async function main() {
  if (!query.has("path") && !query.has("document_id")) { showError({ code: "not_found", message: "" }); return; }
  root.replaceChildren(h("p", { class: "fv-loading" }, "Loading file…"));
  let meta;
  try { meta = await call("metadata", search); } catch (error) { showError(error, main); return; }
  Object.assign(state, { meta, payload: null, mode: "rendered", history: null, panel: false, compare: [], diff: null, drift: null,
    editor: null, source: null, editFailure: null, saving: false, pageEdit: null });
  document.title = `${meta.name} · Qorqbot`;
  parts.head = h("header", { class: "fv-head" });
  parts.notices = h("div");
  parts.tools = h("div", { class: "fv-tools", role: "toolbar", "aria-label": "View options" });
  parts.panel = h("div");
  parts.body = h("div", { class: "fv-body" });
  root.replaceChildren(parts.head, parts.notices, parts.tools, parts.panel, parts.body);
  renderHead(); renderNotices(); renderTools(); renderBody();
  if (meta.managed && meta.managed.history_available && !isVersion()) loadHistory(null).catch(() => {});
  if (meta.binary || meta.preview_kind === "image") { state.payload = { kind: ["image", "pdf", "video"].includes(meta.preview_kind) ? meta.preview_kind : "binary", size: meta.size, preview_bytes: 0, truncated: false }; renderNotices(); renderTools(); renderBody(); return; }
  try { state.payload = await call("content", search); }
  catch (error) { showError(error, main); return; }
  if (state.payload.truncated && state.payload.kind === "html") state.mode = "source";
  renderHead(); renderNotices(); renderTools(); renderBody();
}

watchEditKeys();
// A Files or Viewbox frame can be reused to open a different page.
window.addEventListener("pagehide", () => window.frameElement?.removeAttribute("data-native-pdf"));
window.addEventListener("pageshow", event => {
  if (event.persisted && state.payload?.kind === "pdf") window.frameElement?.setAttribute("data-native-pdf", "");
});
main();
})();
