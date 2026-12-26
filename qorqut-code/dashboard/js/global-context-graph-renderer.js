// `graph` is only copied as Mermaid; what is shown comes from the model in opts.knowledgeGraph.
function contextGlobalKnowledgeGraph(el, graph, opts) {
  const model = opts.knowledgeGraph, byId = model.byId, listeners = new AbortController();
  const listen = (target, type, handler, options) => target.addEventListener(type, handler, {...options, signal: listeners.signal});
  let saved = {};
  try { saved = JSON.parse(ls(opts.storageKey) || "{}") || {}; } catch (_) { /* a damaged saved view is ignored */ }
  const state = model.stateFrom(saved.state);
  let selected = byId.has(saved.selected) ? saved.selected : state.selectedId;
  state.selectedId = selected;
  const kinds = [...new Set(model.knowledge.map(node => node.kind))].sort();
  const shownKinds = new Set(Array.isArray(state.shownKinds) ? state.shownKinds : kinds);

  const MIN_ZOOM = .04, MAX_ZOOM = 4, camera = {k: 1, x: 0, y: 0};   // screen = world * k + (x, y)
  const clampZoom = k => Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, k));
  let width = 0, height = 0, frame = 0, saveTimer = 0, destroyed = false;
  let nodes = [], edges = [], rendered = new Set();   // rendered: ids of the drawn nodes
  let view = {objectIds: [], relationshipIds: [], includedOwners: [], overflowOwners: [], suspendedOwners: []};
  let matches = [], offset = 0, limitMessage = "", projectionNotice = "";

  const sizeTier = (w, h) => w < 480 || h < 360 ? 0 : w < 900 ? 1 : 2;
  const canvasLimit = () => [16, 32, 48][sizeTier(width, height)];
  const visible = from => model.visible(from, {shownKinds, maxOrdinaryNodes: canvasLimit()});
  const page = ownerId => model.page(state, ownerId, shownKinds);
  const copyState = () => JSON.parse(JSON.stringify(state));
  const labelFor = node => model.resultLabel(node);
  const kindName = globalContextGraphKindLabel;
  const pointFor = node => ({x: Number(node.x) || 0, y: Number(node.y) || 0});
  const btn = (attrs, content) => `<button type="button" ${attrs}>${content}</button>`;

  const kindBoxes = kinds.map(kind => `<label><input type="checkbox" data-kind="${esc(kind)}" ${shownKinds.has(kind) ? "checked" : ""}><span>${esc(kindName(kind))}</span></label>`).join("");
  el.innerHTML = '<div class="ctxgraph global-context-knowledge-graph" aria-label="Global context graph">' +
    `<div class="ctxgraph-bar"><span class="ctxgraph-caption">Context graph <small>${esc(opts.caption)}</small></span>` +
    '<div class="ctxgraph-search"><input type="search" aria-label="Search loaded graph records" placeholder="Search loaded records…" autocomplete="off" aria-expanded="false" aria-controls="global-context-graph-results">' +
    '<div class="ctxgraph-results" id="global-context-graph-results" role="listbox" aria-label="Loaded graph search results" hidden></div></div>' +
    btn('data-action="back" class="ctxgraph-back" aria-label="Back to previous focus" title="Back to previous focus" disabled', "← Back") +
    btn('data-action="copy" class="ctxgraph-copy" title="Copy the recorded context graph as Mermaid" aria-label="Copy recorded context graph as Mermaid"', SVG_MAPCOPY) + "</div>" +
    `<div class="ctxgraph-types" role="group" aria-label="Filter visible connection kinds">${kindBoxes}</div>` +
    '<div class="ctxgraph-neighborhood" role="group" aria-label="Connection paging">' +
    '<label for="global-context-page-owner">Connections of</label><select id="global-context-page-owner" data-page-owner aria-label="Choose connections to page"></select>' +
    '<span class="ctxgraph-page-range" data-page-range aria-live="polite"></span>' +
    btn('data-page="-1" class="ctxgraph-control" aria-label="Previous connection page"', "‹") +
    btn('data-page="1" class="ctxgraph-control" aria-label="Next connection page"', "›") + "</div>" +
    '<div class="ctxgraph-canvas" tabindex="0" role="group" aria-label="Global context relationship graph. Drag nodes or the background to move the view; use plus, minus, arrow keys and Fit to navigate.">' +
    '<svg class="ctxgraph-network" role="group" aria-label="Recorded relationship lines; use Tab to select a visible connection"><g class="ctxgraph-edges"></g></svg><div class="ctxgraph-nodes"></div>' +
    '<div class="ctxgraph-empty-state" role="status" aria-live="polite" hidden></div>' +
    `<div class="ctxgraph-zoom">${btn('data-action="out" aria-label="Zoom out"', "−")}<output aria-label="Zoom level">100%</output>` +
    btn('data-action="in" aria-label="Zoom in"', "+") + btn('data-action="fit" title="Fit visible connections" aria-label="Fit visible connections"', SVG_MAPFIT) + "</div>" +
    '<div class="ctxgraph-reader" aria-label="Selected canonical record" aria-live="polite" hidden></div></div>' +
    '<div class="ctxgraph-footer"><div class="ctxgraph-legend"><span><i class="ctxgraph-node-key"></i>Node</span><span><i class="ctxgraph-endpoint-key"></i>Endpoint not loaded</span><span><i class="ctxgraph-relationship-key"></i>Recorded relationship</span></div>' +
    '<span class="ctxgraph-count" aria-live="polite"></span></div><div class="ctxgraph-sr" role="status" aria-live="polite"></div></div>';

  const root = el.querySelector(".ctxgraph"), $ = selector => root.querySelector(selector);
  const canvas = $(".ctxgraph-canvas"), svg = $(".ctxgraph-network"), layer = $(".ctxgraph-nodes"), edgeLayer = $(".ctxgraph-edges");
  const reader = $(".ctxgraph-reader"), search = $(".ctxgraph-search input"), results = $(".ctxgraph-results"), status = $(".ctxgraph-sr");
  const countStatus = $(".ctxgraph-count"), pageOwner = $("[data-page-owner]"), pageRange = $("[data-page-range]"), emptyState = $(".ctxgraph-empty-state");
  const byData = (name, id) => layer.querySelector(`[data-${name}="${CSS.escape(id)}"]`);

  const save = () => {
    if (!opts.storageKey || !width || !height) return;
    state.selectedId = selected;
    state.shownKinds = [...shownKinds];
    const centred = {k: camera.k, cx: (width / 2 - camera.x) / camera.k, cy: (height / 2 - camera.y) / camera.k};
    try { ls(opts.storageKey, JSON.stringify({state, selected, camera: centred})); } catch (_) { /* private mode or full storage */ }
  };
  const persist = () => { clearTimeout(saveTimer); saveTimer = setTimeout(save, 250); };
  const schedule = () => { if (!destroyed && !frame) frame = requestAnimationFrame(() => { frame = 0; if (!destroyed) draw(); }); };

  // Focus at the origin, the rest on rings by link distance. Known positions are kept; new nodes take the widest gap.
  function layout(objects, relations) {
    const focusId = state.focusId, previous = state.positions, ids = new Set(view.objectIds);
    const distance = new Map(ids.has(focusId) ? [[focusId, 0]] : []);
    // a Map also iterates the entries added on the way, which makes this a breadth-first walk
    for (const [id, steps] of distance) {
      for (const other of model.neighborSets.get(id)) if (ids.has(other) && !distance.has(other)) distance.set(other, steps + 1);
    }
    const rings = new Map(), positions = new Map(ids.has(focusId) ? [[focusId, {x: 0, y: 0}]] : []);
    for (const node of objects) {
      if (node.id === focusId) continue;
      const ring = distance.get(node.id) || 1;
      if (!rings.has(ring)) rings.set(ring, []);
      rings.get(ring).push(node);
    }
    const base = {4: 180, 8: 265}[state.pageSize] || 390;
    const kept = node => Number.isFinite(previous[node.id]?.x) && Number.isFinite(previous[node.id]?.y);
    for (const [ring, members] of [...rings].sort(([a], [b]) => a - b)) {
      members.sort((a, b) => a.id.localeCompare(b.id));
      const locked = members.filter(kept), added = members.filter(node => !kept(node)), radius = base + (ring - 1) * 250;
      for (const {id} of locked) positions.set(id, {x: previous[id].x, y: previous[id].y});
      if (!added.length) continue;
      const seed = (ctxGraphHash(focusId) % 360) * Math.PI / 180 + (ring - 1) * .31;
      const slots = Math.max(12, members.length + added.length);
      const taken = locked.map(({id}) => Math.atan2(previous[id].y, previous[id].x));
      for (const node of added) {
        let best, widest = -1;
        for (let slot = 0; slot < slots; slot++) {
          const angle = seed + slot * Math.PI * 2 / slots;
          const gap = Math.min(Math.PI * 2, ...taken.map(other => Math.abs(((angle - other + Math.PI * 3) % (Math.PI * 2)) - Math.PI)));
          if (gap > widest) { best = angle; widest = gap; }
        }
        taken.push(best);
        positions.set(node.id, {x: Math.cos(best) * radius, y: Math.sin(best) * radius});
      }
    }
    for (const node of objects) Object.assign(node, positions.get(node.id));
    state.positions = {...previous, ...Object.fromEntries(objects.filter(node => node.id !== focusId).map(node => [node.id, pointFor(node)]))};
    // A self relationship is a node beside its one end; parallel lines between a pair bend apart.
    const pairs = new Map(), loops = new Map();
    for (const rel of relations) {
      const ends = rel.item.endpoints;
      if (rel.selfLoop) {
        const at = positions.get(ends[0]), slot = loops.get(ends[0]) || 0;
        loops.set(ends[0], slot + 1);
        rel.x = at.x + 46 + slot * 24;
        rel.y = at.y - 46 - slot * 12;
      } else {
        const key = [...ends].sort().join("\0");
        if (!pairs.has(key)) pairs.set(key, []);
        pairs.get(key).push(rel);
      }
    }
    for (const group of pairs.values()) {
      group.sort((a, b) => a.id.localeCompare(b.id)).forEach((rel, index) => { rel.offset = (index - (group.length - 1) / 2) * 20; });
    }
  }

  const make = (tag, properties, decorative) => {
    const element = Object.assign(document.createElement(tag), properties);
    if (decorative) element.setAttribute("aria-hidden", "true");
    return element;
  };
  function makeEntry(node) {
    const entry = make("div", {className: "ctxgraph-node-entry"});
    entry.dataset.nodeEntry = node.id;
    const button = make("button", {type: "button", className: "ctxgraph-node " + String(node.kind).replace(/[^a-zA-Z0-9_-]/g, "-")});
    button.dataset.node = node.id;
    button.setAttribute("aria-pressed", String(selected === node.id));
    button.setAttribute("aria-label", `${labelFor(node)}, ${kindName(node.kind)}`);
    button.title = node.label;
    button.append(make("span", {className: "ctxgraph-dot"}, true));
    entry.append(button);
    entry._label = make("span", {className: "ctxgraph-node-label", textContent: node.label}, true);
    entry.append(entry._label);
    return entry;
  }

  function paintPageControls() {
    const choices = [...new Set([state.focusId, ...view.includedOwners])].filter(id => model.knowledgeIds.has(id));
    pageOwner.replaceChildren(...choices.map(id => Object.assign(document.createElement("option"), {value: id, textContent: byId.get(id).label})));
    const owner = choices.includes(state.pageOwner) ? state.pageOwner : state.focusId;
    pageOwner.value = owner || "";
    const info = owner ? page(owner) : {total: 0};
    pageRange.textContent = info.total ? `${info.start + 1}–${info.end} of ${info.total}` : "No recorded connections";
    $('[data-page="-1"]').disabled = !info.previous;
    $('[data-page="1"]').disabled = !info.next;
    $('[data-action="back"]').disabled = !state.history.length;
  }

  function updateCount() {
    const shown = view.objectIds.length, overflow = view.overflowOwners.length, suspended = view.suspendedOwners.length;
    countStatus.textContent = model.countLabel(shown, view.relationshipIds.length);
    const areas = n => `${n} expanded neighborhood${n === 1 ? " is" : "s are"}`;
    let notice = projectionNotice || (
      suspended && overflow ? `${areas(suspended)} temporarily hidden, and part of the current page is outside the visible-node limit. Use a larger view or change pages to explore.`
      : suspended ? `${areas(suspended)} temporarily hidden at this size. Focus an object to explore it, or use a larger view.`
      : overflow ? `${areas(overflow)} held outside the visible-node limit at this size. Focus an object, change pages, or collapse a neighborhood to explore it.`
      : "");
    status.textContent = notice;
    const focus = byId.get(state.focusId);
    if (!notice && focus) {
      if (!model.neighbors(focus.id).length) notice = `No stored eligible connections for ${focus.label}. Search or browse the complete stored inventory.`;
      else if (!model.neighbors(focus.id, shownKinds).length) notice = `No connections under the active filters for ${focus.label}. Change the filters or search all stored records.`;
    }
    emptyState.hidden = Boolean(shown) && !notice;
    emptyState.dataset.placement = notice ? "notice" : "empty";
    if (!shown) {
      emptyState.textContent = model.knowledge.length
        ? "No eligible objects are available in this view. Search all stored records to open any canonical object or relationship."
        : "No knowledge objects are available in the default graph. Search all stored records to open canonical sources and relationships.";
    } else if (notice) emptyState.textContent = notice;
  }

  function rebuild() {
    if (!width || !height) return;
    view = visible(state);
    const objects = view.objectIds.map(id => byId.get(id)), relations = view.relationshipIds.map(id => byId.get(id));
    layout(objects, relations);
    nodes = [...objects, ...relations.filter(rel => rel.selfLoop)];
    rendered = new Set(nodes.map(node => node.id));
    layer.replaceChildren(...nodes.map(makeEntry));
    edgeLayer.replaceChildren();
    edges = relations.map(rel => {
      const [first, second] = rel.item.endpoints, direct = !rel.selfLoop;
      const path = svgEl("path", {class: `ctxgraph-edge ${direct ? "recorded-line" : "membership"}`,
        "data-edge": `${rel.id}:${direct ? "line" : first}`, "data-relationship": rel.id,
        ...(direct && {tabindex: "0", role: "button", "aria-label": `Recorded relationship ${rel.label}. Select to read its canonical endpoints.`})});
      edgeLayer.append(path);
      return {rel, direct, path, source: direct ? first : rel.id, target: direct ? second : first};
    });
    paintPageControls();
    updateCount();
    draw();
  }

  // Focus, then selection, then best connected get first pick of a label side; the lowest penalty wins.
  function placeLabels() {
    const bounds = canvas.getBoundingClientRect(), placed = [];
    const rank = node => node.id === state.focusId ? 2 : node.id === selected ? 1 : 0;
    const degree = node => model.neighborSets.get(node.id)?.size || node.item.endpoints?.length || 0;
    const overlaps = (a, b) => a.left < b.right + 3 && a.right > b.left - 3 && a.top < b.bottom + 3 && a.bottom > b.top - 3;
    const rows = nodes.map(node => ({node, entry: byData("node-entry", node.id)})).filter(row => row.entry?._label)
      .sort(({node: a}, {node: b}) => rank(b) - rank(a) || degree(b) - degree(a) || a.id.localeCompare(b.id));
    const reserved = [...layer.querySelectorAll(".ctxgraph-node"), ...root.querySelectorAll(".ctxgraph-zoom button")]
      .map(element => ({entry: element.closest(".ctxgraph-node-entry"), box: element.getBoundingClientRect()}));
    if (!reader.hidden) reserved.push({entry: null, box: reader.getBoundingClientRect()});
    for (const {node, entry} of rows) {
      const label = entry._label;
      label.style.visibility = "visible";
      if (node.kind === "relationship" && selected !== node.id && !entry.matches(":hover") && !entry.querySelector("button:focus")) {
        label.style.visibility = "hidden";
        continue;
      }
      let best, lowest = Infinity;
      for (const side of node.id === state.focusId ? ["top", "bottom", "right", "left"]
        : ["right", "left", "top", "bottom", "top-right", "bottom-right", "top-left", "bottom-left"]) {
        label.dataset.side = side;
        const box = label.getBoundingClientRect();
        const outside = box.left < bounds.left + 2 || box.right > bounds.right - 2 || box.top < bounds.top + 2 || box.bottom > bounds.bottom - 2;
        const score = (outside ? 50 : 0) + 25 * reserved.filter(item => item.entry !== entry && overlaps(box, item.box)).length
          + 30 * placed.filter(other => overlaps(box, other)).length;
        if (score < lowest) { best = side; lowest = score; }
      }
      label.dataset.side = best;
      placed.push(label.getBoundingClientRect());
    }
  }

  function draw() {
    if (!width || !height) return;
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    for (const node of nodes) {
      node.sx = node.x * camera.k + camera.x;
      node.sy = node.y * camera.k + camera.y;
      const entry = byData("node-entry", node.id);
      if (!entry) continue;
      entry.style.left = `${node.sx}px`;
      entry.style.top = `${node.sy}px`;
      const button = entry.querySelector("[data-node]");
      button.classList.toggle("selected", selected === node.id);
      button.setAttribute("aria-pressed", String(selected === node.id));
    }
    for (const {rel, direct, path, source, target} of edges) {
      const a = byId.get(source), b = byId.get(target);
      if (direct) {
        const dx = b.sx - a.sx, dy = b.sy - a.sy, length = Math.hypot(dx, dy) || 1, bend = rel.offset * camera.k;
        path.setAttribute("d", `M${a.sx} ${a.sy} Q${(a.sx + b.sx) / 2 - dy / length * bend} ${(a.sy + b.sy) / 2 + dx / length * bend} ${b.sx} ${b.sy}`);
      } else path.setAttribute("d", `M${rel.sx} ${rel.sy} L${b.sx} ${b.sy}`);
      path.classList.toggle("hot", selected === rel.id || selected === a.id || selected === b.id);
    }
    placeLabels();
    $(".ctxgraph-zoom output").textContent = `${Math.round(camera.k * 100)}%`;
  }

  const displayNote = text => `<p class="ctxgraph-display-note">${text}</p>`;
  const limitNote = text => `<p class="ctxgraph-limit-note" role="status">${text}</p>`;
  const summaryOf = item => item.summary ? `<p>${esc(item.summary)}</p>` : "";
  const recordButton = (id, text) => btn(`class="quiet" data-select="${esc(id)}"`, esc(text));
  const section = (title, body) => `<section class="ctxgraph-reader-section"><h4>${title}</h4>${body}</section>`;
  const openButton = btn('class="ctxgraph-open" data-action="open"', "Open →");
  const fillReader = (node, kind, noun, body, actions, rest = "") => {
    reader.hidden = false;
    reader.innerHTML = `<div class="ctxgraph-reader-head"><div><div class="ctxgraph-kind">${kind}</div><h3>${esc(labelFor(node))}</h3></div>` +
      btn(`data-action="clear" class="ctxgraph-reader-close" aria-label="Close ${noun} details"`, "×") +
      `</div>${body}<div class="ctxgraph-reader-actions">${actions}</div>${rest}<div class="ctxgraph-reviews"></div>`;
  };

  function readObject(node) {
    const {id, item} = node, inView = rendered.has(id), expanded = state.expanded.includes(id);
    const linked = model.incident.get(id).map(rel => byId.get(rel))
      .sort((a, b) => String(a.label).localeCompare(String(b.label)) || a.id.localeCompare(b.id));
    const cut = item.relationshipsTruncated || (Number.isSafeInteger(item.relationshipCount) && item.relationshipCount > linked.length);
    const neighbors = model.neighbors(id, shownKinds).length;
    const toggle = (expanded || inView) && neighbors && id !== state.focusId
      ? btn(`class="ctxgraph-reader-action" data-action="${expanded ? "collapse" : "expand"}"`, `${expanded ? "Collapse" : "Expand"} connections · ${neighbors}`) : "";
    fillReader(node, esc(kindName(node.kind)), "record",
      (item.placeholder ? displayNote("More available. Open the record for details.") : "") +
      (cut ? displayNote("More available. Open the record for the rest.") : "") + summaryOf(item) +
      (inView ? "" : limitNote("This record is outside the current view. Use Focus here to open its connections.")) +
      (limitMessage ? limitNote(esc(limitMessage)) : ""),
      btn('class="ctxgraph-reader-action" data-action="focus"', "Focus here") + toggle + openButton +
      `<span>${linked.length} relationship${linked.length === 1 ? "" : "s"}</span>`,
      linked.length ? section("Relationships", linked.map(rel => `<div class="ctxgraph-related-record">${recordButton(rel.id, labelFor(rel))}</div>`).join(""))
        : '<p class="ctxgraph-no-records">No relationships.</p>');
  }

  function readRelationship(node) {
    const {endpoints} = node.item, outside = endpoints.filter(id => !rendered.has(id)).length;
    const rows = endpoints.map((id, index) => `<div class="ctxgraph-endpoint"><span>${index + 1}.</span>${recordButton(id, byId.get(id).label)}</div>`).join("");
    fillReader(node, "Relationship", "relationship",
      (node.selfLoop ? displayNote("Both ends are the same item.") : "") + summaryOf(node.item) +
      section("Connects", rows + (outside ? `<small>${outside} endpoint${outside === 1 ? " is" : "s are"} outside the visible neighborhood.</small>` : "")),
      openButton + `<span>${endpoints.length} end${endpoints.length === 1 ? "" : "s"}</span>`);
  }

  function showReader() {
    const node = selected && byId.get(selected);
    if (!node) {
      reader.hidden = true;
      reader.replaceChildren();
      schedule();
      return;
    }
    (node.kind === "relationship" ? readRelationship : readObject)(node);
    status.textContent = node.label;
    draw();
  }

  // `reading`: false leaves a closed reader alone, which would otherwise ask for a frame.
  const redraw = (reading = selected) => {
    limitMessage = projectionNotice = "";
    rebuild();
    if (reading) showReader();
  };
  const commit = reading => {
    redraw(reading);
    persist();
  };
  // Takes over a draft state unless it would show more nodes than the canvas holds.
  const adopt = (draft, refusal) => {
    const next = visible(draft);
    if (next.overflowOwners.length || next.objectIds.length > canvasLimit()) {
      limitMessage = projectionNotice = refusal;
      updateCount();
      if (selected) showReader();
    } else {
      Object.assign(state, draft);
      commit();
    }
  };

  function select(id) {
    selected = byId.has(id) ? id : null;
    state.selectedId = selected;
    if (selected) model.reveal(state, selected, shownKinds);
    redraw(true);
    if (!selected) {
      status.textContent = "Record selection cleared";
      canvas.focus({preventScroll: true});
    }
    persist();
  }

  function centerOnFocus() {
    const node = byId.get(state.focusId);
    if (!node || !Number.isFinite(node.x)) return;
    camera.x = width / 2 - node.x * camera.k;
    camera.y = height / 2 - node.y * camera.k;
    schedule();
  }

  function showFocus(id) {
    selected = state.selectedId = id;
    redraw(true);
    centerOnFocus();
    persist();
  }

  function focusHere(id) {
    if (!model.setFocus(state, id)) return;
    showFocus(id);
    requestAnimationFrame(() => byData("node", id)?.focus({preventScroll: true}));
  }

  function backFocus() {
    let prior;
    while (!prior && state.history.length) {
      const id = state.history.pop();
      if (model.knowledgeIds.has(id)) prior = id;
    }
    if (!prior) return;
    Object.assign(state, {focusId: prior, pageOwner: prior, expanded: [prior], positions: {}});
    state.pages[prior] = 0;
    showFocus(prior);
  }

  const collapse = () => {
    state.expanded = state.expanded.filter(id => id !== selected);
    if (state.pageOwner === selected) state.pageOwner = state.focusId;
    commit(true);
  };

  function expand() {
    if (!selected || !model.knowledgeIds.has(selected)) return;
    if (!model.neighbors(selected, shownKinds).length) {
      limitMessage = "No substantive recorded connections are available for this object.";
      showReader();
    } else if (state.expanded.includes(selected)) {
      if (selected !== state.focusId) collapse();
    } else {
      const draft = copyState();
      draft.expanded.push(selected);
      draft.pageOwner = selected;
      draft.pages[selected] = Number(draft.pages[selected]) || 0;
      adopt(draft, "This expansion would exceed the visible-node limit at this size. Use Focus here to explore its connections, or collapse another neighborhood.");
    }
  }

  function turnPage(step) {
    const owner = pageOwner.value || state.focusId, info = page(owner), draft = copyState();
    draft.pageOwner = owner;
    model.setPage(draft, owner, info.start + step * info.pageSize, shownKinds);
    adopt(draft, "That page would exceed the visible-node limit while other neighborhoods are expanded. Focus an object or collapse a neighborhood, then try again.");
  }

  function renderSearch() {
    const total = matches.length, end = Math.min(offset + 12, total);
    const options = matches.slice(offset, end).map(node => btn(`role="option" aria-selected="false" data-select="${esc(node.id)}"`,
      `${esc(labelFor(node))}<span>${esc(kindName(node.kind))}${node.kind === "relationship" ? " · relationship" : ""}</span>`)).join("");
    const turner = (step, off, name, arrow) => btn(`class="ctxgraph-control" data-search-page="${step}" ${off ? "disabled" : ""} aria-label="${name} search results"`, arrow);
    results.innerHTML = `<div class="ctxgraph-result-count">${total} matching loaded records</div>` +
      (options || '<div class="ctxgraph-result-count">No matching loaded records.</div>') +
      (total > 12 ? `<div class="ctxgraph-search-pager"><span>${offset + 1}–${end} of ${total}</span>` +
        `${turner(-1, offset === 0, "Previous", "‹")}${turner(1, end >= total, "Next", "›")}</div>` : "");
  }
  const firstResult = () => results.querySelector("button[role=option]");
  const closeSearch = () => {
    search.value = "";
    results.hidden = true;
    search.setAttribute("aria-expanded", "false");
  };

  function zoom(factor, x = width / 2, y = height / 2) {
    const k = clampZoom(camera.k * factor), ratio = k / camera.k;
    Object.assign(camera, {k, x: x - (x - camera.x) * ratio, y: y - (y - camera.y) * ratio});
    schedule();
    persist();
  }

  // Three passes, because the label sides (and so the bounds) move with the scale.
  function fit() {
    if (!nodes.length || !width || !height) return;
    const gutter = Math.min(56, Math.max(20, Math.min(width, height) * .1));
    Object.assign(camera, {k: 1, x: 0, y: 0});
    draw();
    for (let pass = 0; pass < 3; pass++) {
      const boxes = [...layer.querySelectorAll(".ctxgraph-node,.ctxgraph-node-label")]
        .filter(item => getComputedStyle(item).visibility !== "hidden").map(item => item.getBoundingClientRect());
      if (!boxes.length) return;
      const origin = canvas.getBoundingClientRect();
      const extent = (near, far) => {
        const low = Math.min(...boxes.map(box => box[near] - origin[near])), high = Math.max(...boxes.map(box => box[far] - origin[near]));
        return [high - low, (low + high) / 2];
      };
      const [spanX, midX] = extent("left", "right"), [spanY, midY] = extent("top", "bottom");
      const factor = Math.min(1.35, (width - gutter * 2) / Math.max(1, spanX), (height - gutter * 2) / Math.max(1, spanY));
      const worldX = (midX - camera.x) / camera.k, worldY = (midY - camera.y) / camera.k;
      camera.k = clampZoom(camera.k * factor);
      camera.x = width / 2 - worldX * camera.k;
      camera.y = height / 2 - worldY * camera.k;
      draw();
    }
    persist();
  }

  const actions = {
    back: backFocus, expand, fit,
    focus: () => { if (selected && model.knowledgeIds.has(selected)) focusHere(selected); },
    collapse: () => { if (selected && selected !== state.focusId) collapse(); },
    in: () => zoom(1.2),
    out: () => zoom(1 / 1.2),
    clear: () => select(null),
    open: () => { if (selected) opts.onOpen(byId.get(selected)); },
    copy: button => {
      const text = ctxGraphMermaid(graph);
      copyFrom(button, text).then(copied => {
        if (!copied && !destroyed) modal({title: "Recorded context graph · Mermaid", body: `<pre>${esc(text)}</pre>`, width: 620});
      });
    },
  };

  // A drag or pinch is followed by a click that must not select anything (keyboard clicks have detail 0).
  let swallow = false, swallowTimer = 0;
  const clearSwallow = () => { swallow = false; clearTimeout(swallowTimer); swallowTimer = 0; };
  const swallowNext = () => { clearSwallow(); swallow = true; swallowTimer = setTimeout(clearSwallow, 500); };
  const swallowed = event => {
    if (!swallow || event.detail === 0) return false;
    event.preventDefault();
    event.stopPropagation();
    event.stopImmediatePropagation?.();
    clearSwallow();
    return true;
  };

  root.querySelectorAll("[data-kind]").forEach(input => listen(input, "change", () => {
    shownKinds[input.checked ? "add" : "delete"](input.dataset.kind);
    if (state.shownKinds) state.shownKinds = [...shownKinds];
    commit();
  }));
  listen(pageOwner, "change", () => {
    state.pageOwner = model.knowledgeIds.has(pageOwner.value) ? pageOwner.value : state.focusId;
    limitMessage = projectionNotice = "";
    paintPageControls();
    updateCount();
    persist();
  });
  listen(root, "click", event => {
    if (swallowed(event)) return;
    const button = event.target.closest("button");
    if (!button) return;
    const {node, select: record, page: step, searchPage, action} = button.dataset;
    if (node) select(node);
    else if (record) { select(record); closeSearch(); }
    else if (step) turnPage(Number(step));
    else if (searchPage) {
      offset = Math.max(0, Math.min(Math.floor((matches.length - 1) / 12) * 12, offset + Number(searchPage) * 12));
      renderSearch();
      firstResult()?.focus({preventScroll: true});
    } else actions[action]?.(button);
  });
  listen(edgeLayer, "click", event => {
    if (swallowed(event)) return;
    const edge = event.target.closest("path[data-relationship]");
    if (edge) select(edge.dataset.relationship);
  });
  listen(edgeLayer, "keydown", event => {
    const edge = event.target.closest("path[data-relationship][role=button]");
    if (!edge || (event.key !== "Enter" && event.key !== " ")) return;
    event.preventDefault();
    select(edge.dataset.relationship);
  });
  listen(search, "input", () => {
    const query = search.value.trim().toLocaleLowerCase();
    matches = query ? model.canonical.filter(node => model.searchText(node).includes(query)) : [];
    offset = 0;
    results.hidden = !query;
    search.setAttribute("aria-expanded", String(!!query));
    if (!query) return;
    renderSearch();
    status.textContent = `${matches.length} matching stored records`;
  });
  listen(search, "keydown", event => {
    if (event.key === "Escape") { closeSearch(); matches = []; }
    else if (event.key === "Enter" && matches.length) { event.preventDefault(); select(matches[offset].id); }
    else if (event.key === "ArrowDown" && !results.hidden) { event.preventDefault(); firstResult()?.focus(); }
  });
  const PAN = {ArrowLeft: [-30, 0], ArrowRight: [30, 0], ArrowUp: [0, -30], ArrowDown: [0, 30]};
  listen(canvas, "keydown", event => {
    const {key} = event, move = PAN[key];
    const act = move ? () => { camera.x -= move[0]; camera.y -= move[1]; schedule(); persist(); }
      : key === "+" || key === "=" ? actions.in : key === "-" ? actions.out : key === "0" ? fit : null;
    if (act) { event.preventDefault(); act(); }
    else if (key === "Escape") select(null);
  });
  listen(root, "keydown", event => { if (event.key === "Tab") event.stopPropagation(); });

  // One pointer drags a node or the background, two pinch; either starts after 4px of movement.
  const pointers = new Map(), captured = new Set();
  let drag = null, pinch = null;
  const pointAt = event => {
    const rect = canvas.getBoundingClientRect();
    return {x: event.clientX - rect.left, y: event.clientY - rect.top};
  };
  const capture = id => {
    try { canvas.setPointerCapture(id); captured.add(id); } catch (_) { /* the pointer ended during a route change */ }
  };
  const release = id => {
    try { if (canvas.hasPointerCapture(id)) canvas.releasePointerCapture(id); } catch (_) { /* already released */ }
    captured.delete(id);
  };
  const dropPointers = () => {
    pointers.clear();
    drag = pinch = null;
    canvas.classList.remove("dragging");
  };
  const endGesture = moved => {
    if (moved) swallowNext();
    const active = [...pointers.keys()];
    dropPointers();
    active.forEach(release);
  };
  const spread = () => {
    const [a, b] = [...pointers.values()];
    return {distance: Math.hypot(a.x - b.x, a.y - b.y), cx: (a.x + b.x) / 2, cy: (a.y + b.y) / 2};
  };
  listen(window, "pointerdown", clearSwallow, {capture: true});
  listen(canvas, "pointerdown", event => {
    if (event.button !== 0 || event.target.closest(".ctxgraph-zoom,.ctxgraph-reader,.ctxgraph-control,.ctxgraph-empty-state") || pointers.size >= 2) return;
    const at = pointAt(event);
    pointers.set(event.pointerId, at);
    if (pointers.size < 2) {
      drag = {id: event.pointerId, start: at, last: at, node: event.target.closest("[data-node]")?.dataset.node || null, moved: false};
      return;
    }
    const now = spread();
    pinch = {...now, k: camera.k, wx: (now.cx - camera.x) / camera.k, wy: (now.cy - camera.y) / camera.k, moved: false};
    [...pointers.keys()].forEach(capture);
    drag = null;
  });
  listen(window, "pointermove", event => {
    if (!pointers.has(event.pointerId)) return;
    const at = pointAt(event);
    pointers.set(event.pointerId, at);
    if (pinch && pointers.size === 2) {
      const now = spread();
      if (Math.abs(now.distance - pinch.distance) > 4 || Math.hypot(now.cx - pinch.cx, now.cy - pinch.cy) > 4) pinch.moved = true;
      if (!pinch.moved) return;
      camera.k = clampZoom(pinch.k * now.distance / Math.max(1, pinch.distance));
      camera.x = now.cx - pinch.wx * camera.k;
      camera.y = now.cy - pinch.wy * camera.k;
      schedule();
      persist();
      return;
    }
    if (!drag || drag.id !== event.pointerId) return;
    if (!drag.moved && Math.hypot(at.x - drag.start.x, at.y - drag.start.y) > 4) {
      drag.moved = true;
      capture(event.pointerId);
      canvas.classList.add("dragging");
    }
    const dx = at.x - drag.last.x, dy = at.y - drag.last.y;
    drag.last = at;
    if (!drag.moved) return;
    if (!drag.node) {
      camera.x += dx;
      camera.y += dy;
    } else if (model.knowledgeIds.has(drag.node)) {
      const node = byId.get(drag.node);
      node.x += dx / camera.k;
      node.y += dy / camera.k;
      state.positions[node.id] = pointFor(node);
    }
    draw();
    persist();
  });
  const endPointer = event => {
    if (pointers.has(event.pointerId)) endGesture(pinch || (drag?.id === event.pointerId && drag.moved));
  };
  const cancelPointers = () => { if (pointers.size) endGesture(pinch || drag?.moved); };
  listen(window, "pointerup", endPointer);
  listen(window, "pointercancel", endPointer);
  listen(canvas, "lostpointercapture", endPointer);
  listen(window, "blur", cancelPointers);
  listen(document, "visibilitychange", () => { if (document.hidden) cancelPointers(); });
  listen(canvas, "wheel", event => {
    event.preventDefault();
    const at = pointAt(event);
    zoom(Math.exp(-event.deltaY * (event.deltaMode === 1 ? .025 : .0015)), at.x, at.y);
  }, {passive: false});

  // The first measurement restores the saved camera, or fits.
  const resize = () => {
    if (destroyed) return;
    const w = canvas.clientWidth, h = canvas.clientHeight;
    if (!w || !h || (w === width && h === height)) return;
    const first = !width;
    camera.x += (w - width) / 2;
    camera.y += (h - height) / 2;
    width = w;
    height = h;
    model.setCapacity(state, [4, 8, 12][sizeTier(w, h)], selected, shownKinds);
    redraw();
    if (!first) return;
    const {cx, cy, k} = saved.camera || {};
    if ([cx, cy, k].every(Number.isFinite) && k >= MIN_ZOOM && k <= MAX_ZOOM) {
      Object.assign(camera, {k, x: width / 2 - cx * k, y: height / 2 - cy * k});
      draw();
    } else fit();
  };
  const observer = new ResizeObserver(resize);
  observer.observe(canvas);
  listen(window, "pagehide", save);
  if (selected) model.reveal(state, selected, shownKinds);
  rebuild();
  showReader();
  resize();
  return {
    fit,
    destroy() {
      if (destroyed) return;
      destroyed = true;
      clearTimeout(saveTimer);
      cancelAnimationFrame(frame);
      save();
      observer.disconnect();
      listeners.abort();
      [...captured].forEach(release);
      dropPointers();
      clearSwallow();
    },
  };
}
