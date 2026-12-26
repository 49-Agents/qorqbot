// One stored line is one block. A line starting "-" is a task whose ball status is keyed by its trimmed text.
const NT_SOFT_BREAK = "\u2028";   // stored soft break inside a block, shown as LF
const NT_DIVIDER = "\u2E3B";

// An invisible "\u2063flags\u2063 " token after the task marker holds bold.
function ntParseRaw(raw) {
  raw ||= "";
  const task = raw.match(/^([ \t]*)-[ \t]?/), marker = task?.[0] || "";
  let rest = raw.slice(marker.length);
  const token = rest.match(/^\u2063([^\u2063]*)\u2063 ?/);
  if (token) rest = rest.slice(token[0].length);
  return {marker, meta: {bold: !!token?.[1].split(",").includes("b")}, display: ((task?.[1] || "") + rest).replaceAll(NT_SOFT_BREAK, "\n")};
}
const ntBuildMetaToken = meta => meta.bold ? "\u2063b\u2063 " : "";
const ntDisp = (es, i) => ntParseRaw(es.lines[i]).display;
const ntIsRuleAt = (es, i) => (es.lines[i] || "").trim() === NT_DIVIDER;
const ntStatusKey = (es, i) => ntDisp(es, i).trim();
function ntLineStatus(es, i) {
  return es.statuses[ntStatusKey(es, i)] || "todo";
}
function ntSetStatus(es, i, status) {
  const key = ntStatusKey(es, i);
  if (status === "todo") delete es.statuses[key]; else es.statuses[key] = status;
}
function ntPruneStatuses(es) {
  const live = new Set(es.lines.map((_, i) => ntStatusKey(es, i)));
  for (const key of Object.keys(es.statuses)) if (!live.has(key)) delete es.statuses[key];
}
const ntBlockText = b => b.textContent.replace(/\u200B/g, "");
function ntBlocks(es) {
  return es.lines.map((raw, i) => {
    if (ntIsRuleAt(es, i)) return {rule: true, task: false, bold: false, text: ""};
    const {meta, display} = ntParseRaw(raw);
    return {rule: false, task: ntIsTaskLine(raw), bold: meta.bold, text: display};
  });
}
function ntComposeRaw(b) {
  if (b.rule) return NT_DIVIDER;
  const text = b.text.replaceAll("\n", NT_SOFT_BREAK), meta = ntBuildMetaToken({bold: b.bold});
  return b.task ? `- ${meta}${text}` : text && meta + text;
}
function ntMakeBlock(es, i) {
  const el = document.createElement("div");
  el.dataset.i = i;
  if (ntIsRuleAt(es, i)) {
    el.className = "ntline ntrule";
    el.contentEditable = "false";
    el.innerHTML = '<div class="ntrulehr"></div>';
    return el;
  }
  const raw = es.lines[i], task = ntIsTaskLine(raw), {meta, display} = ntParseRaw(raw);
  el.className = ["ntline", task && "nttask", meta.bold && "bold"].filter(Boolean).join(" ");
  if (task && ntStatusClosed(ntLineStatus(es, i))) el.classList.add("done");
  if (display) el.append(display);
  if (!display || display.endsWith("\n")) el.append(document.createElement("br"));
  return el;
}
const ntOrdered = s => s.a.i < s.f.i || (s.a.i === s.f.i && s.a.pos <= s.f.pos) ? [s.a, s.f] : [s.f, s.a];

// o = {state, host, paper, overlay, locked(), changed(), save(), blur(), extra, plain, label, docId, gutterId}
// state {lines, statuses} is edited in place; extra {get(), focus(), set(value, focus)} is a host field sharing the undo history.
// Selection points are {i: block index, pos: offset in the block's shown text}.
function ntLinesEditor(o) {
  const es = o.state, plain = o.plain, locked = () => !!o.locked?.();
  const doc = document.createElement("div"), gutter = document.createElement("div");
  let history = [], historyIndex = 0, restoring = false, shown = "";
  const stamp = () => JSON.stringify([es.lines, es.statuses]);
  const block = (text = "", task = false, bold = false, rule = false) => ({rule, task, bold, text});
  const isRuleNode = node => node.classList.contains("ntrule");
  // Plain files keep their raw characters: no task, divider, bold or soft-break encoding.
  const blocks = () => plain ? es.lines.map(text => block(text)) : ntBlocks(es);
  const compose = b => plain ? b.text : ntComposeRaw(b);
  const soften = text => plain ? text : text.replaceAll("\n", NT_SOFT_BREAK);
  const nodeText = node => plain ? node.textContent : ntBlockText(node);
  function makeBlock(_, i) {
    if (!plain) return ntMakeBlock(es, i);
    const el = document.createElement("div");
    el.dataset.i = i;
    el.className = "ntline";
    el.append(es.lines[i] || document.createElement("br"));
    return el;
  }

  function setEditable(on) {
    if (!on) { doc.contentEditable = "false"; return; }
    doc.contentEditable = "plaintext-only";
    if (doc.contentEditable !== "plaintext-only") doc.contentEditable = "true";
  }
  function docBlocks() {
    const out = [];
    for (const node of doc.childNodes) {
      if (node.nodeType === 3 && node.nodeValue) out.push(block(node.nodeValue));
      if (node.nodeType !== 1) continue;
      out.push(isRuleNode(node) ? block("", false, false, true) : block(nodeText(node), node.classList.contains("nttask"), node.classList.contains("bold")));
    }
    return out.length ? out : [block()];
  }
  function point(node, offset) {
    if (!doc.contains(node)) return null;
    const kids = doc.children;
    if (node === doc) {
      if (!kids.length) return {i: 0, pos: 0};
      const i = Math.min(offset, kids.length - 1);
      return {i, pos: offset >= kids.length ? nodeText(kids[i]).length : 0};
    }
    let top = node;
    while (top.parentNode !== doc) top = top.parentNode;
    const i = Array.prototype.indexOf.call(kids, top);
    if (isRuleNode(top)) return {i, pos: 0};
    const range = document.createRange();
    range.setStart(top, 0);
    range.setEnd(node, offset);
    const shownText = range.toString();
    return {i, pos: (plain ? shownText : shownText.replace(/\u200B/g, "")).length};
  }
  function selection() {
    const s = getSelection();
    if (!s.rangeCount) return null;
    const a = point(s.anchorNode, s.anchorOffset), f = point(s.focusNode, s.focusOffset);
    return a && f ? {a, f} : null;
  }
  function range() {
    const s = selection();
    return s && ntOrdered(s);
  }
  const empty = (a, f) => a.i === f.i && a.pos === f.pos;
  function domPoint({i, pos}) {
    const el = doc.children[i];
    if (!el) return [doc, doc.childNodes.length];
    if (isRuleNode(el)) return [doc, i];
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    for (let node, seen = 0; (node = walker.nextNode()); seen += node.nodeValue.length)
      if (pos <= seen + node.nodeValue.length) return [node, pos - seen];
    return [el, 0];
  }
  const select = (a, f = a) => getSelection().setBaseAndExtent(...domPoint(a), ...domPoint(f));
  const clampPoint = p => { const i = Math.min(p.i, es.lines.length - 1); return {i, pos: Math.min(p.pos, nodeText(doc.children[i]).length)}; };
  const focusDoc = () => doc.focus({preventScroll: true});
  const focused = () => document.activeElement === doc;
  function focusLine(index, pos) {
    const n = doc.children.length;
    if (!n) return;
    const rule = k => isRuleNode(doc.children[k]);
    let i = Math.max(0, Math.min(index, n - 1));
    while (i < n - 1 && rule(i)) { i++; pos = 0; }
    while (i > 0 && rule(i)) { i--; pos = Infinity; }
    if (rule(i)) return;
    if (!focused()) focusDoc();
    select({i, pos: Math.min(pos, nodeText(doc.children[i]).length)});
    doc.children[i].scrollIntoView({block: "nearest"});
  }
  const focusEnd = () => focusLine(es.lines.length - 1, Infinity);

  function render() {
    setEditable(!locked());
    doc.replaceChildren(...es.lines.map(makeBlock));
    renderBalls();
    paintOverlay();
    shown = stamp();
  }
  // Balls live beside the editable text: a non-editable node at a block start would collapse range ends.
  function renderBalls() {
    if (plain) return;
    gutter.replaceChildren(...es.lines.flatMap((raw, i) => {
      if (!ntIsTaskLine(raw) || ntIsRuleAt(es, i)) return [];
      const wrap = document.createElement("span");
      wrap.className = "ntballwrap";
      wrap.innerHTML = ntBallHtml(ntLineStatus(es, i), i);
      const press = next => e => { e.preventDefault(); e.stopPropagation(); setStatus(i, next); };
      wrap.firstChild.onclick = press(ntNextStatus);
      wrap.firstChild.oncontextmenu = press(ntToggleBlockedStatus);
      return [wrap];
    }));
    placeBalls();
  }
  function placeBalls() {
    for (const ball of gutter.querySelectorAll(".ntball")) {
      const line = doc.children[Number(ball.dataset.i)];
      if (line) ball.parentNode.style.top = `calc(${line.offsetTop}px + 15.5px * 1.75 / 2)`;
    }
  }
  function paintOverlay() {
    if (o.overlay) o.overlay.hidden = !(es.lines.length <= 1 && !es.lines[0] && !focused());
  }
  function setStatus(i, next) {
    if (locked()) return;
    ntSetStatus(es, i, next(ntLineStatus(es, i)));
    const ball = gutter.querySelector(`.ntball[data-i="${i}"]`), now = ntLineStatus(es, i);
    if (ball) {
      ball.className = `ntball ntb-${now}`;
      ball.setAttribute("aria-label", ntBallLabel(now));
      doc.children[i]?.classList.toggle("done", ntStatusClosed(now));
    }
    changed();
  }
  function changed() {
    shown = stamp();
    record();
    o.changed?.();
  }
  function commit(lines, caret) {
    es.lines = lines;
    render();
    if (caret) focusLine(caret.i, caret.pos);
    changed();
  }
  const commitBlocks = (list, i, pos) => commit(list.map(compose), {i, pos});
  // Replaces [a,f] with text; each "\n" starts a block unless soft.
  function editRange(a, f, text, soft = false) {
    const list = blocks(), first = list[a.i], last = list[f.i];
    const head = first.rule ? "" : first.text.slice(0, a.pos), tail = last.rule ? "" : last.text.slice(f.pos);
    const like = value => compose(block(value, !first.rule && first.task, !first.rule && first.bold));
    const parts = soft ? [text] : text.split("\n"), end = parts.at(-1);
    const middle = parts.length === 1 ? [like(head + end + tail)] : [like(head + parts[0]), ...parts.slice(1, -1), end + soften(tail)];
    commit([...list.slice(0, a.i).map(compose), ...middle, ...list.slice(f.i + 1).map(compose)],
      {i: a.i + (soft ? 0 : parts.length - 1), pos: parts.length === 1 ? head.length + end.length : end.length});
  }
  const merge = (list, k) => {
    const at = list[k].text.length;
    list[k].text += list.splice(k + 1, 1)[0].text;
    commitBlocks(list, k, at);
  };
  function rangeText(a, f) {
    return blocks().slice(a.i, f.i + 1).map((b, k) => {
      const s = b.rule ? NT_DIVIDER : b.text, from = k ? 0 : a.pos;
      const piece = s.slice(from, a.i + k === f.i ? f.pos : s.length);
      return b.task && from === 0 ? "- " + piece : piece;
    }).join("\n");
  }
  function replace(a, f, text, soft) { rememberSelection(); editRange(a, f, text, soft); }

  function structuralInput(e) {
    const type = e.inputType;
    if (locked()) return e.preventDefault();
    if (e.isComposing) return;
    const ends = range();
    if (!ends) return;
    const [a, f] = ends, multi = a.i !== f.i;
    const take = action => { e.preventDefault(); rememberSelection(); action(); };
    if (type === "insertParagraph") return take(() => editRange(a, f, "\n"));
    if (type === "insertLineBreak") return take(() => editRange(a, f, "\n", !plain));
    if (type === "insertFromDrop" || type === "deleteByDrag") return e.preventDefault();
    if (!type.startsWith("delete")) {
      if (multi && type.startsWith("insert")) take(() => editRange(a, f, e.data || ""));
      return;
    }
    if (multi) return take(() => editRange(a, f, ""));
    if (a.pos !== f.pos) return;
    const list = blocks(), b = list[a.i];
    if (type.includes("Backward") && a.pos === 0) {
      if (b.task) return take(() => { b.task = false; commitBlocks(list, a.i, 0); });
      if (a.i === 0) return;
      const previous = list[a.i - 1];
      return take(() => {
        if (!previous.rule) return merge(list, a.i - 1);
        list.splice(a.i - 1, 1);
        commitBlocks(list, a.i - 1, 0);
      });
    }
    if (type.includes("Forward") && a.pos === b.text.length && a.i < list.length - 1) take(() => {
      if (!list[a.i + 1].rule) return merge(list, a.i);
      list.splice(a.i + 1, 1);
      commitBlocks(list, a.i, b.text.length);
    });
  }
  function beforeInput(e) {
    const type = e.inputType;
    if (type === "historyUndo" || type === "historyRedo") { e.preventDefault(); return undoRedo(type === "historyRedo"); }
    structuralInput(e);
    if (!e.defaultPrevented) rememberSelection();
  }
  function input(e) {
    const list = docBlocks(), s = selection();
    if (!plain && s && s.a.i === s.f.i && !e.isComposing) {
      const b = list[s.a.i];
      if (b && !b.rule && !b.task && b.text.startsWith("-")) {   // typing "-" first makes a task
        b.task = true;
        b.text = b.text.slice(1).replace(/^\s/, "");
        return commitBlocks(list, s.a.i, Math.max(0, s.a.pos - 1));
      }
    }
    if ([...doc.childNodes].some(n => n.nodeType !== 1 || !n.classList.contains("ntline"))) return commit(list.map(compose), s?.a);
    es.lines = list.map(compose);
    placeBalls();
    paintOverlay();
    changed();
  }
  function keydown(e) {
    const mod = e.ctrlKey || e.metaKey, key = e.key, lower = key.toLowerCase();
    if (mod && !e.altKey && (lower === "z" || lower === "y")) {
      if (e.isComposing) return;
      e.preventDefault();
      e.stopPropagation();
      undoRedo(lower === "y" || e.shiftKey);
    } else if (key === "Enter" && !mod && !e.isComposing && !locked()) {
      // plaintext-only reports Enter and Shift+Enter alike, so decide here
      const ends = range();
      if (!ends) return;
      e.preventDefault();
      replace(...ends, "\n", !plain && e.shiftKey);
    } else if (mod && (lower === "s" || key === "Enter")) {
      e.preventDefault();
      o.save?.();
    } else if (mod && lower === "b") {
      e.preventDefault();
      if (!plain) toggleBold();
    } else if (mod && e.altKey && !e.isComposing && (key === "=" || key === "+")) {
      e.preventDefault();
      if (!plain) insertDivider();
    }
  }
  function clipboard(e, cut) {
    const ends = range();
    if (!ends || empty(...ends)) return;
    e.preventDefault();
    e.clipboardData.setData("text/plain", rangeText(...ends));
    if (cut && !locked()) replace(...ends, "");
  }
  function paste(e) {
    e.preventDefault();
    if (locked()) return;
    const text = (e.clipboardData?.getData("text/plain") || "").replace(/\r\n?/g, "\n"), ends = range();
    if (text && ends) replace(...ends, text);
  }
  function insertDivider() {
    const s = selection();
    if (!s || locked()) return;
    const i = s.f.i, at = ntStatusKey(es, i) === "" ? i : i + 1;
    commit([...es.lines.slice(0, at), NT_DIVIDER, ...(i === es.lines.length - 1 ? [""] : []), ...es.lines.slice(i + 1)], {i: at + 1, pos: 0});
  }
  // Patches classes in place so the selection stays.
  function toggleBold() {
    const ends = range();
    if (!ends || locked()) return;
    const list = blocks(), indexes = [];
    for (let i = ends[0].i; i <= ends[1].i; i++) if (!list[i].rule) indexes.push(i);
    if (!indexes.length) return;
    const on = !indexes.every(i => list[i].bold);
    for (const i of indexes) { list[i].bold = on; doc.children[i]?.classList.toggle("bold", on); }
    es.lines = list.map(compose);
    changed();
  }
  // Triple-click stays in its block: native paragraph selection would take the next boundary too.
  function mousedown(e) {
    const line = e.button === 0 && e.detail === 3 && e.target.closest(".ntline");
    if (!line || isRuleNode(line)) return;
    e.preventDefault();
    const i = Number(line.dataset.i);
    focusDoc();
    select({i, pos: 0}, {i, pos: nodeText(line).length});
  }

  function snapshot() {
    let focus = o.extra?.focus() || null;
    if (!focus && focused()) focus = selection();
    return {extra: o.extra?.get(), lines: es.lines.slice(), statuses: {...es.statuses}, focus};
  }
  const resetHistory = () => { history = [snapshot()]; historyIndex = 0; };
  function rememberSelection() { history[historyIndex].focus = snapshot().focus; }
  function record() {
    if (restoring) return;
    const next = snapshot(), same = s => JSON.stringify([s.extra, s.lines, s.statuses]);
    if (same(next) === same(history[historyIndex])) return;
    history.splice(historyIndex + 1);
    history.push(next);
    if (history.length > 200) history.shift();
    historyIndex = history.length - 1;
  }
  const reselect = s => select(clampPoint(s.a), clampPoint(s.f));
  function undoRedo(redo) {
    const index = historyIndex + (redo ? 1 : -1), past = history[index];
    if (locked() || !past) return;
    historyIndex = index;
    restoring = true;
    es.lines = past.lines.slice();
    es.statuses = {...past.statuses};
    render();
    const focus = past.focus;
    if (!o.extra?.set(past.extra, focus)) {   // true: the host field took the caret
      if (focus?.a) { focusDoc(); reselect(focus); }
      else focusLine(0, 0);
    }
    changed();
    restoring = false;
  }
  function sync() {
    if (shown === stamp()) return;
    const s = caret();
    render();
    if (s) reselect(s);
    resetHistory();
  }
  const caret = () => focused() ? selection() : null;
  function placeCaret(s) {
    if (!s?.a || !s.f || !doc.children.length) return false;
    focusDoc();
    reselect(s);
    return true;
  }
  function insertText(value, at) {
    const words = String(value ?? "").replace(/\r\n?/g, "\n").trim();
    if (!words || locked()) return false;
    if (!caret() && !placeCaret(at)) focusEnd();
    const ends = range();
    if (!ends) return false;
    const [a, f] = ends, list = blocks();
    const head = list[a.i].rule ? "" : list[a.i].text.slice(0, a.pos), tail = list[f.i].rule ? "" : list[f.i].text.slice(f.pos);
    replace(a, f, (head && !/\s$/.test(head) ? " " : "") + words + (tail && !/^[\s.,;:!?)]/.test(tail) ? " " : ""));
    return true;
  }

  doc.className = "ntdoc";
  gutter.className = "ntgutter";
  if (o.docId) doc.id = o.docId;
  if (o.gutterId) gutter.id = o.gutterId;
  for (const [name, value] of Object.entries({role: "textbox", "aria-multiline": "true", "aria-label": o.label || "Note"})) doc.setAttribute(name, value);
  doc.spellcheck = false;
  Object.assign(doc, {onbeforeinput: beforeInput, oninput: input, onkeydown: keydown,
    oncopy: e => clipboard(e, false), oncut: e => clipboard(e, true), onpaste: paste, ondrop: e => e.preventDefault(),
    onmousedown: mousedown, onfocus: () => paintOverlay(), onblur: () => setTimeout(() => { paintOverlay(); o.blur?.(); }, 0)});
  gutter.onmousedown = e => e.preventDefault();
  const resizeObserver = new ResizeObserver(() => placeBalls());
  resizeObserver.observe(doc);
  o.host.replaceChildren(...(plain ? [doc] : [doc, gutter]));
  let pressed = null;
  o.paper?.addEventListener("mousedown", e => { pressed = e.target; }, true);
  o.paper?.addEventListener("click", e => {
    if (doc.contains(e.target) || e.target.closest(".ntball") || pressed !== e.target) return;
    const s = getSelection();
    if (s.rangeCount && !s.isCollapsed && doc.contains(s.getRangeAt(0).commonAncestorContainer)) return;
    focusEnd();
  });
  render();
  resetHistory();
  return {doc, render, sync, setEditable, focusLine, placeBalls, record, rememberSelection, undoRedo, caret, placeCaret, insertText,
    destroy: () => resizeObserver.disconnect()};
}
