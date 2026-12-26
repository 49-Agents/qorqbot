// Tests cut this file at the dashed marker lines, at MD_TAGS and at frameNode: each slice must keep running on its own.
(() => {
"use strict";
const API = "/api/root/files", PAGE = 20, VIEWER = "/files/view";
const root = document.getElementById("fv");
const search = location.search, query = new URLSearchParams(search);
const framed = window.self !== window.top;

// Inside the Files pane (#explorer) the dashboard's appearance is followed.
if (location.hash === "#explorer" && framed) {
  try {
    const host = window.parent.document.documentElement;
    const follow = () => {
      const computed = window.parent.getComputedStyle(host), own = document.documentElement.style;
      for (const name of "bg surface elevated line line-2 hover fg fg-2 accent accent-fg sans mono ok warn danger".split(" ")) {
        own.setProperty(`--${name}`, computed.getPropertyValue(`--${name}`));
      }
      own.colorScheme = host.dataset.theme === "light" ? "light" : "dark";
    };
    follow();
    document.body.classList.add("fv-embedded");
    const observer = new MutationObserver(follow);
    observer.observe(host, {attributes: true, attributeFilter: ["data-theme", "style"]});
    window.addEventListener("pagehide", () => observer.disconnect(), {once: true});
  } catch (_) { /* a parent of another origin keeps the standalone look */ }
}

function h(tag, props, ...kids) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value == null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) node.append(kid);   // one by one: a large diff is too many arguments
  return node;
}

const ICONS = {
  link: "M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1",
  copy: "M9 9h11v11H9zM15 5V3H3v12h2",
  download: "M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5",
  eye: "M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12m13 0a3 3 0 1 0-6 0 3 3 0 0 0 6 0",
  source: "m8 5-7 7 7 7m8-14 7 7-7 7",
};
function icon(name) {
  const SVG = "http://www.w3.org/2000/svg", svg = document.createElementNS(SVG, "svg"), path = document.createElementNS(SVG, "path");
  const attrs = {viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": "1.7", "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true"};
  for (const [key, value] of Object.entries(attrs)) svg.setAttribute(key, value);
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}
function iconButton(name, label, props) {
  return h("button", {class: "fv-btn fv-icon", type: "button", title: label, "aria-label": label, ...props}, icon(name));
}
function downloadButton(url) {
  return h("a", {class: "fv-btn fv-icon", href: url, download: "", title: "Download", "aria-label": "Download"}, icon("download"));
}
function copyLink(url, label) {
  return iconButton("link", label, {onclick: event => copy(event.currentTarget, new URL(url, location.origin).href, "Link to copy")});
}

// copyFrom shows its own feedback; when the browser refuses, the text goes into a selected field for Ctrl+C.
async function copy(pressed, text, name) {
  root.querySelector(".fv-manual")?.remove();
  if (await copyFrom(pressed, text)) return;
  const manual = h("textarea", {class: "fv-manual", readonly: "", "aria-label": name});
  manual.value = text;
  (pressed.closest(".fv-head") || pressed.closest("li") || root).append(manual);
  manual.focus();
  manual.select();
}

function fmtSize(bytes) {
  if (!Number.isFinite(bytes)) return "";
  let unit = 0;
  for (; bytes >= 1024 && unit < 4; unit++) bytes /= 1024;
  return `${unit ? bytes.toFixed(bytes < 10 ? 1 : 0) : bytes} ${["B", "KiB", "MiB", "GiB", "TiB"][unit]}`;
}

// Resolves to the reply's data; a failure is an Error with a `code`.
async function call(action, extra, options) {
  const failure = (message, code, status) => Object.assign(new Error(message), {code, status});
  let response, body = null;
  try { response = await fetch(`${API}/${action}${extra}`, {headers: {Accept: "application/json"}, cache: "no-store", ...options}); }
  catch (_) { throw failure("The server could not be reached.", "network"); }
  try { body = await response.json(); } catch (_) { /* not JSON */ }
  if (!response.ok || body?.status !== "ok") throw failure(body?.error?.message || "The request failed.", body?.error?.code || "request_failed", response.status);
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
  root.replaceChildren(h("section", {class: "fv-error", role: "alert"}, h("h2", {}, title), h("p", {}, text),
    error.code === "network" ? button("Try again", retry) : null));
}

const MD_TAGS = new Set("p h1 h2 h3 h4 h5 h6 ul ol li blockquote pre code em strong s hr br table thead tbody tr th td details summary span a".split(" "));
const MD_DROP = new Set("script style template noscript iframe object embed svg math form textarea".split(" "));

// A link into this app may only open another file in the viewer.
function safeHref(href) {
  try {
    const url = new URL(href, location.origin);
    if (url.origin === location.origin) return url.pathname === VIEWER && url.search ? url.pathname + url.search : null;
    return ["http:", "https:", "mailto:"].includes(url.protocol) ? url.href : null;
  } catch (_) { return null; }
}

// Server HTML is copied through this allowlist, never inserted as markup.
function rebuild(target, source) {
  for (const node of source.childNodes) {
    if (node.nodeType === Node.TEXT_NODE) target.append(document.createTextNode(node.data));
    if (node.nodeType !== Node.ELEMENT_NODE || MD_DROP.has(node.localName)) continue;
    let tag = node.localName;
    if (tag === "img") {
      // Only embedded data images are kept; any other leaves its alt text and names no resource.
      const src = node.getAttribute("src") || "";
      if (!src.startsWith("data:image/")) {
        target.append(document.createTextNode(node.getAttribute("alt") || ""));
        continue;
      }
      const image = document.createElement("img");
      image.setAttribute("src", src);
      for (const name of ["alt", "title"]) {
        const value = node.getAttribute(name);
        if (value != null) image.setAttribute(name, value);
      }
      target.append(image);
    } else if (!MD_TAGS.has(tag)) rebuild(target, node);
    else {
      const href = tag === "a" ? safeHref(node.getAttribute("href") || "") : null;
      if (tag === "a" && !href) tag = "span";
      const element = document.createElement(tag), cls = node.getAttribute("class") || "";
      if (href) {
        element.setAttribute("href", href);
        element.setAttribute("target", "_blank");
        element.setAttribute("rel", "noopener noreferrer");
      }
      if ((tag === "code" && /^language-[\w-]+$/.test(cls)) || (tag === "details" && cls === "frontmatter")) element.className = cls;
      rebuild(element, node);
      target.append(element);
    }
  }
}

// ------------------------------------------------------------ Previews
function markdownNode(html) {
  const article = h("article", {class: "fv-md"});
  rebuild(article, new DOMParser().parseFromString(html, "text/html").body);
  return article;
}

function textNode(text) { return h("pre", {class: "fv-text wrap", tabindex: "0"}, text); }

function csvNode(payload) {
  const [head, ...rows] = payload.rows;
  const row = (cells, tag) => h("tr", {}, cells.map(cell => h(tag, {}, cell)));
  return h("div", {class: "fv-csv", tabindex: "0", role: "region", "aria-label": "CSV preview"},
    h("table", {}, head ? h("thead", {}, row(head, "th")) : null, h("tbody", {}, rows.map(cells => row(cells, "td")))));
}

function frameNode(payload) {
  // The server's page route runs scripts in a unique origin (no allow-same-origin, no top navigation), out of reach
  // of this app and its session. Without that URL an inert copy is shown.
  const page = state.meta?.urls?.page;
  const frame = h("iframe", {class: "fv-frame", title: page ? "HTML page" : "HTML preview (scripts and network disabled)", ...(page && {src: page}),
    sandbox: page ? "allow-scripts allow-forms allow-popups allow-modals" : "", referrerpolicy: "no-referrer"});
  if (!page) frame.setAttribute("srcdoc", payload.frame_prefix + (payload.rendered ?? payload.text));
  return frame;
}

// ------------------------------------------------------------ History
function diffNode(text) {
  const lines = text.split("\n");
  // The "---"/"+++" header only repeats internal identifiers.
  if (/^--- /.test(lines[0]) && /^\+\+\+ /.test(lines[1] || "")) lines.splice(0, 2);
  return h("pre", {class: "fv-text fv-diff", tabindex: "0"}, lines.map(line =>
    h("span", {class: /^(@@|\+\+\+|---)/.test(line) ? "hunk" : line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : ""}, line || " ")));
}

function isVersion() { return state.meta?.current === false; }

function historyQuery(extra) {
  const {document_id, project_id} = state.meta.managed;
  return `?${new URLSearchParams({document_id, ...(project_id && {project_id}), ...extra})}`;
}

async function toggleHistory() {
  state.panel = !state.panel;
  renderHead();
  if (!state.panel) return parts.panel.replaceChildren();
  renderHistory();
  parts.panel.querySelector("h2")?.focus();
  if (!state.history || state.history.error) {
    state.history = null;
    renderHistory();
    await loadHistory();
  }
}

async function loadHistory(before) {
  try {
    const data = await call("history", historyQuery({...(before && {before_version: before}), limit: PAGE}));
    if (!before) state.history = {versions: [], next: null};
    state.history.versions.push(...data.versions);
    Object.assign(state.history, {next: data.next_before_version, error: null});
  } catch (error) {
    state.history ||= {versions: [], next: null};
    state.history.error = error.message;
  }
  renderHistory();
}

function versionRow(item, index) {
  const number = item.history_version, viewing = isVersion() && state.meta.version.history_version === number;
  const link = `${VIEWER}${historyQuery(number && {version: number})}`;
  const marks = [index === 0 && "Latest saved version", viewing && "Viewing now"].filter(Boolean).join(" · ");
  const checkbox = h("input", {type: "checkbox", checked: state.compare.includes(number), "aria-label": `Select version ${number} to compare`,
    onchange: event => {
      state.compare = event.target.checked ? [...state.compare, number].slice(-2) : state.compare.filter(value => value !== number);
      renderHistory();
    }});
  return h("li", {},
    h("span", {class: "ver"}, `v${number}`),
    h("span", {class: "meta"}, `${sjDateTime(item.created_at)} · ${item.author_name || item.author_id}`, marks ? h("small", {}, marks) : null),
    h("span", {class: "fv-history-actions"}, h("label", {}, checkbox, "Compare"),
      viewing ? null : h("a", {class: "fv-btn", href: link}, "View"), copyLink(link, "Copy link")));
}

function renderHistory() {
  if (!state.panel) return;
  const {history: saved, compare, diff} = state;
  const muted = (text, role) => h("p", {class: "fv-muted", role}, text);
  const panel = h("section", {class: "fv-history", id: "fv-history", "aria-label": "Saved versions"},
    h("h2", {tabindex: "-1"}, "Saved versions"),
    h("div", {class: "fv-muted"}, "Versions saved by Qorqbot. The file shown as current is the file on disk."));
  if (!saved) panel.append(h("p", {class: "fv-loading"}, "Loading versions…"));
  else {
    if (saved.error) panel.append(muted(saved.error, "alert"));
    else if (!saved.versions.length) panel.append(muted("No saved versions yet."));
    panel.append(h("ol", {}, saved.versions.map(versionRow)), h("div", {class: "fv-history-actions"},
      button("Compare selected", runCompare, {disabled: compare.length !== 2}),
      saved.next ? button("Older versions", () => loadHistory(saved.next)) : null));
  }
  if (diff) {
    panel.append(h("h2", {}, `Changes from version ${diff.from_version} to version ${diff.to_version}`));
    if (diff.diff_truncated) panel.append(banner("warn", null, "The comparison is very long and is shown only in part."));
    panel.append(diff.diff ? diffNode(diff.diff) : muted("These versions are identical."));
  }
  parts.panel.replaceChildren(panel);
}

async function runCompare() {
  const [from_version, to_version] = [...state.compare].sort((a, b) => a - b);
  try { state.diff = await call("history", historyQuery({from_version, to_version})); }
  catch (error) { state.history.error = error.message; state.diff = null; }
  renderHistory();
}

// ------------------------------------------------------------ Content editing
// The server marks what is editable and sends the hash it read; a save returns that hash, so a file changed since
// it was opened is refused. A preview cut at the read limit is not the whole file, so it is never edited.
function editable() { return Boolean(state.meta?.editable && !state.payload?.truncated); }

function pageTextEditable() {
  return editable() && Array.isArray(state.meta.edit_modes) && state.meta.edit_modes.includes("page_text");
}

function button(label, onclick, attrs, classes = "fv-btn") {
  return h("button", {class: classes, type: "button", ...attrs, onclick}, label);
}

function banner(tone, role, ...kids) { return h("div", {class: `fv-banner ${tone}`, role}, ...kids); }

function failureBanner({message, conflict}) {
  return banner("warn", "alert", message, conflict ? button("Reload the file", () => main()) : null);
}

function editButtons() {
  if (!editable() || state.editor || state.pageEdit) return [];
  if (!pageTextEditable()) return [button("Edit", startEdit, {title: "Edit this file"})];
  return [button("Edit text", startPageEdit, {title: "Click a text on the page to change it"}),
    button("Edit source", startEdit, {title: "Edit the file's source"})];
}

function changed() { return Boolean(state.editor) && state.editor.value !== state.source; }

function startEdit() {
  if (!editable() || state.editor) return;
  const text = state.payload?.text, source = typeof text === "string" ? text : "";
  const editor = h("textarea", {class: "fv-editor", spellcheck: "false", "aria-label": `Edit ${state.meta.name}`});
  editor.value = source;
  Object.assign(state, {source, editor, editFailure: null, saving: false});
  renderEdit();
  editor.focus?.();
}

function renderEdit() {
  parts.tools.hidden = true;
  parts.body.replaceChildren(h("div", {class: "fv-edit"},
    state.editFailure ? failureBanner(state.editFailure) : null,
    h("div", {class: "fv-edit-bar"}, h("span", {class: "fv-muted"}, "Editing · Ctrl+S or Cmd+S saves"),
      button(state.saving ? "Saving…" : "Save", saveEdit, {disabled: state.saving}, "fv-btn primary"),
      button("Cancel", cancelEdit)),
    state.editor));
}

function postSave(change) {
  return call("save", "", {method: "POST", headers: {Accept: "application/json", "Content-Type": "application/json"}, body: JSON.stringify(change)});
}

// Reloading brings the hash the next save is checked against.
async function afterSave(saved) {
  await main();
  parts.notices.append(banner("info", "status",
    saved.unchanged ? "No changes to save" : saved.committed && saved.version ? `Saved as version ${saved.version}` : "Saved"));
}

async function saveEdit() {
  if (!state.editor || state.saving) return;
  const text = state.editor.value;
  Object.assign(state, {saving: true, editFailure: null});
  renderEdit();
  let saved;
  try { saved = await postSave({path: state.meta.path, text, expected_sha256: state.meta.sha256}); }
  catch (error) {
    const conflict = error.code === "conflict";
    const message = conflict ? "This file changed since you opened it, so nothing was saved." : error.message || "The file could not be saved.";
    Object.assign(state, {saving: false, editFailure: {conflict, message}});
    renderEdit();
    return;
  }
  Object.assign(state, {saving: false, editor: null, source: null, editFailure: null});
  await afterSave(saved);
}

// An editable run is a text node with a non-blank character outside inert elements. The server applies the same rule
// (PAGE_BLANK is Python's str.isspace), so each edit names a run the file holds.
const PAGE_UNEDITABLE = new Set(["script", "style", "title", "textarea", "noscript", "template"]);
const PAGE_BLANK = /^[\t\n\v\f\r \u001c-\u001f\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]*$/;

// Same-origin so this script can change the clicked text; no scripts, forms, popups or top navigation.
function editFrame(payload) {
  const frame = h("iframe", {class: "fv-frame", title: "HTML page (scripts and network disabled)", sandbox: "allow-same-origin", referrerpolicy: "no-referrer"});
  frame.setAttribute("srcdoc", (payload.frame_prefix || "") + (payload.rendered ?? payload.text ?? ""));
  return frame;
}

// `occurrence` counts from 1 among equal texts, as the page was loaded.
function pageRuns(top) {
  const runs = [], seen = new Map();
  const walk = (parent, inert) => {
    for (const child of parent.childNodes || []) {
      if (child.nodeType === 1) walk(child, inert || PAGE_UNEDITABLE.has(String(child.localName || "").toLowerCase()));
      else if (child.nodeType === 3 && !inert && !PAGE_BLANK.test(child.data)) {
        const old = child.data;
        seen.set(old, (seen.get(old) || 0) + 1);
        runs.push({node: child, old, value: old, occurrence: seen.get(old)});
      }
    }
  };
  walk(top, false);
  return runs;
}

function pageEdits() {
  return (state.pageEdit?.runs || []).filter(run => run.value !== run.old)
    .map(run => ({old: run.old, occurrence: run.occurrence, new: run.value}));
}

function renderPageBar() {
  const edit = state.pageEdit;
  if (!edit) return;
  const total = pageEdits().length;
  if (edit.count) edit.count.textContent = total === 1 ? "1 text changed" : `${total} texts changed`;
  if (edit.save) {
    edit.save.disabled = edit.saving || !total;
    edit.save.textContent = edit.saving ? "Saving…" : "Save";
  }
  edit.notices?.replaceChildren(...(edit.failure ? [failureBanner(edit.failure)] : []));
}

function startPageEdit() {
  if (!pageTextEditable() || state.pageEdit || state.editor) return;
  const frame = editFrame(state.payload || {}), wrapper = h("div", {class: "fv-page-frame"}, frame), notices = h("div");
  const count = h("span", {class: "fv-muted"}, "0 texts changed");
  const save = button("Save", savePageEdit, {disabled: true}, "fv-btn primary");
  state.pageEdit = {frame, wrapper, count, save, notices, runs: [], document: null, box: null, failure: null, saving: false};
  frame.addEventListener("load", () => pageLoaded(frame));
  parts.tools.hidden = true;
  renderHead();
  parts.body.replaceChildren(h("div", {class: "fv-edit fv-page-edit"}, notices,
    h("div", {class: "fv-edit-bar"}, count, save, button("Cancel", cancelPageEdit)), wrapper));
  renderPageBar();
}

function pageLoaded(frame) {
  const edit = state.pageEdit, page = edit?.frame === frame && frame.contentDocument;
  if (!page) return;
  edit.document = page;
  edit.runs = pageRuns(page.documentElement);
  const style = page.createElement("style");
  style.textContent = ".fv-page-changed{outline:2px solid #c9a064;outline-offset:-2px}";
  (page.head || page.documentElement).append(style);
  page.addEventListener("click", pageClicked);
  page.addEventListener("keydown", saveKey);   // after a click the keyboard is in the framed page
}

function pageClicked(event) {
  const edit = state.pageEdit;
  if (!edit?.document) return;
  const {clientX: x, clientY: y} = event, run = runAtPoint(edit.runs, edit.document, x, y, event.target);
  if (!run) return closePageEditor();
  event.preventDefault();
  openPageEditor(run, x, y);
}

// The run under the pointer, else the first one inside the clicked element.
function runAtPoint(runs, page, x, y, target) {
  const node = page.caretPositionFromPoint ? page.caretPositionFromPoint(x, y)?.offsetNode : page.caretRangeFromPoint?.(x, y)?.startContainer;
  return runs.find(run => run.node === node) || (target?.nodeType === 1 && runs.find(run => target.contains(run.node))) || null;
}

function openPageEditor(run, x, y) {
  const edit = state.pageEdit;
  if (!edit) return;
  const area = h("textarea", {class: "fv-page-input", spellcheck: "false", "aria-label": "Text to change"});
  area.value = run.value;
  const box = h("div", {class: "fv-page-editor", role: "dialog", "aria-label": "Change this text"}, area,
    h("div", {class: "fv-page-editor-actions"},
      button("OK", () => changeRunText(run, area.value), {}, "fv-btn primary"), button("Cancel", closePageEditor)));
  // Near the click and inside the frame, taking the box as 300 x 170 px.
  const within = (at, room) => `${Math.max(0, Math.min(at, Math.max(0, room)))}px`;
  box.style.left = within(x || 0, (edit.frame.offsetWidth || 0) - 300);
  box.style.top = within((y || 0) + 12, (edit.frame.offsetHeight || 0) - 170);
  closePageEditor();
  Object.assign(edit, {box, open: {run, area}});
  edit.wrapper.append(box);
  area.focus();
  area.select();
}

function closePageEditor() {
  const edit = state.pageEdit;
  if (!edit?.box) return;
  edit.box.remove();
  edit.box = edit.open = null;
}

function changeRunText(run, text) {
  run.value = run.node.data = text;
  run.node.parentElement?.classList?.toggle("fv-page-changed", text !== run.old);
  closePageEditor();
  renderPageBar();
}

async function savePageEdit() {
  const edit = state.pageEdit;
  if (!edit || edit.saving) return;
  if (edit.open) changeRunText(edit.open.run, edit.open.area.value);   // text still in the small editor counts
  const edits = pageEdits();
  if (!edits.length) return;
  Object.assign(edit, {saving: true, failure: null});
  renderPageBar();
  let saved;
  try { saved = await postSave({path: state.meta.path, expected_sha256: state.meta.sha256, edits}); }
  catch (error) {
    Object.assign(edit, {saving: false, failure: {conflict: error.code === "conflict", message: error.message || "The file could not be saved."}});
    renderPageBar();
    return;
  }
  Object.assign(state, {pageEdit: null, saving: false});
  await afterSave(saved);
}

function openTextChanged() {
  const open = state.pageEdit?.open;
  return Boolean(open) && open.area.value !== open.run.value;
}

function leaveEditing() {
  Object.assign(state, {editor: null, source: null, editFailure: null, saving: false, pageEdit: null});
  renderHead();
  renderTools();
  renderBody();
}

function cancelPageEdit() {
  if (!state.pageEdit || ((pageEdits().length || openTextChanged()) && !window.confirm("Discard your changes to this page?"))) return;
  leaveEditing();
}

function cancelEdit() {
  if (changed() && !window.confirm("Discard your changes to this file?")) return;
  leaveEditing();
}

function saveKey(event) {
  if (!(state.editor || state.pageEdit) || event.altKey || !(event.ctrlKey || event.metaKey) || (event.key || "").toLowerCase() !== "s") return;
  event.preventDefault();
  if (state.editor) saveEdit();
  else savePageEdit();
}

// ------------------------------------------------------------ The page
const fresh = () => ({payload: null, mode: "rendered", panel: false, history: null, compare: [], diff: null,
  editor: null, source: null, editFailure: null, saving: false, pageEdit: null});
const state = {meta: null, ...fresh()};
const parts = {};

function renderHead() {
  const {meta, payload} = state, text = payload?.text;
  parts.head.replaceChildren(
    h("div", {class: "fv-title"}, h("h1", {}, meta.name), h("div", {class: "fv-path"}, meta.path)),
    h("div", {class: "fv-actions"}, editButtons(),
      copyLink(meta.urls.copy, isVersion() ? "Copy version link" : "Copy link"),
      typeof text === "string" ? iconButton("copy", payload.truncated ? "Copy preview" : "Copy text",
        {onclick: event => copy(event.currentTarget, text, "Text to copy")}) : null,
      downloadButton(meta.urls.download),
      meta.managed?.history_available ? button("History", toggleHistory, {"aria-pressed": String(state.panel), "aria-controls": "fv-history"}) : null));
}

function renderNotices() {
  const {meta, payload} = state, notices = [];
  const note = (tone, ...kids) => notices.push(banner(tone, "note", ...kids));
  if (isVersion()) {
    note("info", `This is saved version ${meta.version.history_version}, not the current file. `,
      h("a", {class: "fv-btn", href: meta.urls.current}, "Back to current"));
  }
  if (payload) {
    const {kind, images} = payload;
    if (payload.truncated) note("warn", `Showing the first ${fmtSize(payload.preview_bytes)} of ${fmtSize(payload.size)}. `, downloadButton(meta.urls.download));
    if (kind === "csv") {
      const cuts = [payload.rows_truncated && "rows", payload.columns_truncated && "columns", payload.cells_truncated && "long cells"].filter(Boolean);
      if (cuts.length) note("warn", `The table preview is limited (${cuts.join(", ")} shortened). Download for everything.`);
    }
    if ((kind === "html" || kind === "markdown") && images?.unavailable) {
      const count = images.unavailable === 1 ? "An image" : `${images.unavailable} images`;
      note("info", images.historical
        ? `${count} in this saved version cannot be shown: saved versions do not include the page's image files.`
        : `${count} used by this page could not be shown (missing, not permitted, too large or beyond the preview limits).`);
    }
    if (kind === "text" && payload.csv_unparseable) note("info", "This file could not be read as a table, so it is shown as text.");
    if (kind === "markdown" && payload.html == null) note("info", "This document is too large to render, so its source is shown.");
  }
  parts.notices.replaceChildren(...notices);
}

function renderTools() {
  const {payload, mode} = state;
  const rendered = payload && (payload.kind === "markdown" && payload.html != null ? "Rendered" : {csv: "Table", html: "Preview"}[payload.kind]);
  const tools = rendered ? [[rendered, "rendered", "eye"], ["Source", "source", "source"]].map(([label, value, image]) =>
    iconButton(image, label, {"aria-pressed": String(mode === value), onclick: () => { state.mode = value; renderTools(); renderBody(); }})) : [];
  if (payload?.kind === "html" && mode === "rendered" && !state.meta?.urls?.page && /<script\b/i.test(payload.text)) {
    tools.push(h("span", {class: "fv-muted"}, "Static preview. Download and open the HTML file to use its JavaScript features."));
  }
  parts.tools.replaceChildren(...tools);
  parts.tools.hidden = !rendered;
}

function renderBody() {
  const {payload, meta} = state;
  if (!payload) return parts.body.replaceChildren(h("p", {class: "fv-loading"}, "Loading…"));
  const {kind} = payload, download = () => downloadButton(meta.urls.download);
  if (kind === "binary") {
    return parts.body.replaceChildren(h("section", {class: "fv-error"}, h("h2", {}, "No preview for this file"),
      h("p", {}, "It is not text, so it is not shown here. Download it to open it elsewhere."), download()));
  }
  const failed = message => () => parts.body.replaceChildren(h("p", {class: "fv-error", role: "alert"}, message), download());
  let node;
  if (kind === "pdf") node = h("iframe", {class: "fv-pdf", src: meta.urls.pdf, title: meta.name});
  else if (kind === "image") node = h("img", {class: "fv-image", src: meta.urls.image, alt: meta.name, onerror: failed("This image could not be displayed.")});
  else if (kind === "video") {
    // #t=0.001: Safari on a phone otherwise shows a blank box until Play.
    node = h("video", {class: "fv-video", src: `${meta.urls.video}#t=0.001`, controls: "", preload: "metadata", playsinline: "",
      onerror: failed("This video could not be played.")});
  } else if (kind === "text" || state.mode === "source" || (kind === "markdown" && payload.html == null)) node = textNode(payload.text);
  else if (kind === "markdown") node = markdownNode(payload.html);
  else if (kind === "csv") node = csvNode(payload);
  else node = frameNode(payload);
  root.classList.toggle("fv-fill", framed && (node.classList.contains("fv-frame") || node.classList.contains("fv-pdf")));
  root.classList.toggle("fv-watch", kind === "video");
  root.classList.toggle("fv-framed", framed);
  window.frameElement?.toggleAttribute("data-native-pdf", kind === "pdf");
  parts.body.replaceChildren(node);
}

function renderContent() {
  renderNotices();
  renderTools();
  renderBody();
}

async function main() {
  if (!query.has("path") && !query.has("document_id")) return showError({code: "not_found", message: ""});
  root.replaceChildren(h("p", {class: "fv-loading"}, "Loading file…"));
  let meta;
  try { meta = await call("metadata", search); } catch (error) { return showError(error, main); }
  Object.assign(state, {meta, ...fresh()});
  document.title = `${meta.name} · Qorqbot`;
  parts.head = h("header", {class: "fv-head"});
  parts.notices = h("div");
  parts.tools = h("div", {class: "fv-tools", role: "toolbar", "aria-label": "View options"});
  parts.panel = h("div");
  parts.body = h("div", {class: "fv-body"});
  root.replaceChildren(parts.head, parts.notices, parts.tools, parts.panel, parts.body);
  renderHead();
  renderContent();
  if (meta.managed?.history_available && !isVersion()) loadHistory().catch(() => {});
  const preview = meta.preview_kind;
  if (meta.binary || preview === "image") {
    state.payload = {kind: ["image", "pdf", "video"].includes(preview) ? preview : "binary", size: meta.size, preview_bytes: 0, truncated: false};
    return renderContent();
  }
  try { state.payload = await call("content", search); } catch (error) { return showError(error, main); }
  if (state.payload.truncated && state.payload.kind === "html") state.mode = "source";
  renderHead();
  renderContent();
}

document.addEventListener("keydown", saveKey);
window.addEventListener("beforeunload", event => {
  if (!changed() && !pageEdits().length && !openTextChanged()) return;
  event.preventDefault();
  event.returnValue = "Your changes are not saved.";
});
// A Files frame can be reused to open a different page.
window.addEventListener("pagehide", () => window.frameElement?.removeAttribute("data-native-pdf"));
window.addEventListener("pageshow", event => {
  if (event.persisted && state.payload?.kind === "pdf") window.frameElement?.setAttribute("data-native-pdf", "");
});
main();
})();
