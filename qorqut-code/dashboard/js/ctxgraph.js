const ctxGraphHash = s => Array.from(String(s)).reduce((h, c) => (h * 31 + c.codePointAt(0)) >>> 0, 0);

// Nodes and edges of the context data, keyed "type:id"; a topic id keeps only that topic and what it is linked to.
function ctxRelationshipGraph(data, topicId) {
  const key = item => `${item.type}:${item.id}`;
  let edges = data.edges.map(edge => ({...edge, source: key(edge.source), target: key(edge.target), kind: edge.role}));
  let items = data.nodes;
  const rootId = topicId ? `topic:${topicId}` : null;
  if (rootId) {
    edges = edges.filter(edge => edge.source === rootId || edge.target === rootId);
    const ids = new Set([rootId, ...edges.flatMap(edge => [edge.source, edge.target])]);
    items = items.filter(item => ids.has(key(item)));
  }
  const colors = {topic: '#849a75', material: '#b3b7bd', person: '#72a99f', task: '#d88a85', table: '#83b5cf', agent: '#b997c2', relationship: '#b69861'};
  const nodes = items.map(item => ({id: key(item), item, kind: item.type, label: item.label, tip: item.summary || '', path: item.path || null, color: colors[item.type] || '#aaaaaa'}));
  return {rootId, nodes, edges};
}

// Deterministic start plus a bounded spring and collision pass; saved nodes stay put.
function ctxGraphLayout(graph, saved = {}) {
  const nodes = graph.nodes.map(n => ({...n})), byId = new Map(nodes.map(n => [n.id, n]));
  const adjacency = new Map(nodes.map(n => [n.id, []]));
  for (const {source, target} of graph.edges) {
    if (source === target) continue;
    adjacency.get(source).push(byId.get(target));
    adjacency.get(target).push(byId.get(source));
  }
  const degree = n => adjacency.get(n.id).length;
  const visited = new Set(), components = [];
  for (const seed of [...nodes].sort((a, b) => degree(b) - degree(a) || a.id.localeCompare(b.id))) {
    if (visited.has(seed.id)) continue;
    const members = [seed];
    visited.add(seed.id);
    for (const member of members) for (const next of adjacency.get(member.id)) {
      if (!visited.has(next.id)) { visited.add(next.id); members.push(next); }
    }
    components.push(members);
  }
  const sizes = components.map(members => Math.max(180, Math.sqrt(members.length) * 190));
  const shelf = Math.max(0, ...sizes, Math.sqrt(sizes.reduce((sum, size) => sum + (size + 120) ** 2, 0)));
  let x = 0, y = 0, rowHeight = 0;
  components.forEach((members, index) => {
    const size = sizes[index];
    if (x && x + size > shelf) { x = 0; y += rowHeight + 120; rowHeight = 0; }
    const cx = x + size / 2, cy = y + size / 2;
    members.forEach((n, i) => {
      const angle = i * 2.39996, r = 65 * Math.sqrt(i);
      Object.assign(n, {x: cx + Math.cos(angle) * r, y: cy + Math.sin(angle) * r, cx, cy});
    });
    x += size + 120;
    rowHeight = Math.max(rowHeight, size);
  });
  for (const n of nodes) {
    if (n.id === graph.rootId) n.x = n.y = 0;
    const p = saved[n.id];
    n.fixed = !!p && [p.x, p.y].every(v => Number.isFinite(v) && Math.abs(v) < 1e7);
    if (n.fixed) { n.x = p.x; n.y = p.y; }
  }
  // a new node starts beside its saved neighbours, wherever they were dragged
  for (const n of nodes) {
    const linked = n.fixed ? [] : adjacency.get(n.id).filter(other => other.fixed);
    if (!linked.length) continue;
    const angle = (ctxGraphHash(n.id) % 360) * Math.PI / 180;
    n.x = linked.reduce((sum, other) => sum + other.x, 0) / linked.length + 150 * Math.cos(angle);
    n.y = linked.reduce((sum, other) => sum + other.y, 0) / linked.length + 150 * Math.sin(angle);
  }
  const move = (n, dx, dy) => { if (!n.fixed && n.id !== graph.rootId) { n.x += dx; n.y += dy; } };
  const iterations = nodes.some(n => !n.fixed) ? 240 : 0;
  for (let iteration = 0; iteration < iterations; iteration++) {
    const cooling = 1 - iteration / 300;
    const apart = (a, b, dx, dy, dist, f) => { move(a, dx / dist * f, dy / dist * f); move(b, -dx / dist * f, -dy / dist * f); };
    for (const e of graph.edges) {
      const a = byId.get(e.source), b = byId.get(e.target), dx = b.x - a.x, dy = b.y - a.y, dist = Math.hypot(dx, dy) || 1;
      apart(a, b, dx, dy, dist, Math.max(-20, Math.min(20, (dist - (e.kind === "contains" ? 155 : 170)) * .06)) * cooling);
    }
    const cells = new Map();   // collisions are only looked for in the 3x3 cells around a node
    nodes.forEach((n, i) => {
      const cx = Math.floor(n.x / 155), cy = Math.floor(n.y / 155);
      for (let col = cx - 1; col <= cx + 1; col++) for (let row = cy - 1; row <= cy + 1; row++) {
        for (const j of cells.get(`${col},${row}`) || []) {
          const b = nodes[j];
          let dx = n.x - b.x, dy = n.y - b.y;
          if (!dx && !dy) dx = dy = .1;
          const dist = Math.hypot(dx, dy);
          if (dist < 115) apart(n, b, dx, dy, dist, (115 - dist) * .24 * cooling);
        }
      }
      const key = `${cx},${cy}`;
      if (!cells.has(key)) cells.set(key, []);
      cells.get(key).push(i);
    });
    for (const n of nodes) move(n, (n.cx - n.x) * .001 * cooling, (n.cy - n.y) * .001 * cooling);
  }
  return nodes;
}

// Screen point where an edge toward `to` leaves node `n` (people are drawn as triangles).
function ctxGraphAnchor(n, to) {
  const dx = to.sx - n.sx, dy = to.sy - n.sy, length = Math.hypot(dx, dy) || 1, ux = dx / length, uy = dy / length, r = n.radius;
  let distance = r;
  if (n.kind === "person") {
    const corners = [[0, -r], [r, r], [-r, r]];
    const hits = corners.flatMap((a, i) => {
      const b = corners[(i + 1) % 3], vx = b[0] - a[0], vy = b[1] - a[1], den = ux * vy - uy * vx;
      if (Math.abs(den) < .00001) return [];
      const t = (a[0] * vy - a[1] * vx) / den, u = (a[0] * uy - a[1] * ux) / den;
      return t >= 0 && u >= 0 && u <= 1 ? [t] : [];
    });
    if (hits.length) distance = Math.min(...hits);
  }
  return {x: n.sx + ux * (distance + 1), y: n.sy + uy * (distance + 1)};
}

function ctxGraphMermaid(graph) {
  const ids = new Map(graph.nodes.map((n, i) => [n.id, `n${i}`]));
  return ["graph LR",
    ...graph.nodes.map(n => `  ${ids.get(n.id)}["${mmText(n.label).replace(/[<>]/g, "").replace(/&/g, "and")}"]`),
    ...graph.edges.map(e => `  ${ids.get(e.source)} ${e.membership ? "---|endpoint|" : `-->|${mmText(e.role || e.kind)}|`} ${ids.get(e.target)}`),
  ].join("\n") + "\n";
}

// Returns {fit(), destroy()}. A graph with opts.knowledgeGraph is drawn by the global renderer instead.
function contextGraph(el, graph, opts = {}) {
  if (opts.knowledgeGraph) return contextGlobalKnowledgeGraph(el, graph, opts);
  const abort = new AbortController();
  const listen = (target, name, run, options) => target.addEventListener(name, run, {...options, signal: abort.signal});
  const stored = (key, fallback) => { try { return JSON.parse(ls(key) || fallback); } catch (_) { return null; } };
  const saved = stored(opts.storageKey, "{}") || {};
  const nodes = ctxGraphLayout(graph, saved.positions || {}), byId = new Map(nodes.map(n => [n.id, n]));
  const degrees = new Map(nodes.map(n => [n.id, 0]));
  for (const e of graph.edges) for (const id of [e.source, e.target]) degrees.set(id, degrees.get(id) + 1);
  let selected = byId.has(saved.selected) ? saved.selected : null, neighbors = new Set();
  let width = 0, height = 0, frame = 0, saveTimer = 0, destroyed = false;
  const camera = {k: 1, x: 0, y: 0}, minZoom = .03, maxZoom = 4;
  const clampZoom = k => Math.max(minZoom, Math.min(maxZoom, k));
  const typeNames = Object.assign(Object.create(null), {task: 'Tasks', person: 'People', table: 'Tables', agent: 'Agents', topic: 'Topics', material: 'Materials',
    project: 'Projects', idea: 'Ideas', note: 'Notes', transcript: 'Transcripts', occurrence: 'Occurrences', event: 'Events',
    company: 'Companies', platform: 'Platforms', other: 'Other', relationship: 'Relationships'});
  const graphKinds = [...new Set(nodes.map(n => n.kind))];
  for (const kind of graphKinds) typeNames[kind] ??= kind.replace(/[-_]+/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
  // type filters: v4 also remembers which types it has seen; v3 and v2 are older saved forms
  let preference = stored('ctxgraph-types-v4', 'null');
  if (!Array.isArray(preference?.shown) || !Array.isArray(preference.known)) {
    const v3 = stored('ctxgraph-types-v3', 'null');
    const old = Array.isArray(v3) ? v3 : stored('ctxgraph-types-v2', 'null');
    preference = {shown: Array.isArray(old) ? old : graphKinds,
      known: ['task', 'person', 'table', 'agent', 'topic', 'material', ...(Array.isArray(v3) ? ['relationship'] : [])]};
  }
  const shownTypes = new Set(preference.shown), knownTypes = new Set(preference.known);
  for (const kind of graphKinds) {
    if (!knownTypes.has(kind)) shownTypes.add(kind);
    knownTypes.add(kind);
  }
  const isVisible = n => shownTypes.has(n.kind) || n.id === selected || neighbors.has(n.id) || n.id === graph.rootId;
  const arrowId = 'context-arrow-' + newRequestId();
  const action = (name, label, content, title = '') => `<button type="button" data-action="${name}"${title && ` title="${title}"`} aria-label="${label}">${content}</button>`;
  el.innerHTML = `<div class="ctxgraph" aria-label="Context graph">
    <div class="ctxgraph-bar"><span class="ctxgraph-caption">Graph</span>
      <div class="ctxgraph-search"><input type="search" aria-label="Find a node in this map" placeholder="Find a node…" autocomplete="off"><div class="ctxgraph-results" hidden></div></div>
      <label class="ctxgraph-links"><input type="checkbox" ${ls("ctxgraph-links") !== "0" ? "checked" : ""}> All links</label>
      ${action('copy', 'Copy graph as Mermaid', SVG_MAPCOPY, 'Copy graph as Mermaid')}
    </div>
    <div class="ctxgraph-types">${Object.entries(typeNames).filter(([kind]) => graphKinds.includes(kind)).map(([kind, label]) => `<label><input type="checkbox" data-kind="${esc(kind)}" ${shownTypes.has(kind) ? 'checked' : ''}>${esc(label)}</label>`).join('')}</div>
    <div class="ctxgraph-canvas" tabindex="0" role="group" aria-label="Context map. Drag nodes to arrange; drag the background to pan. Use plus, minus and arrow keys to navigate.">
      <svg class="ctxgraph-network" aria-hidden="true"><defs><marker id="${arrowId}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 1 L 9 5 L 0 9 Z" fill="#a6aaa6"></path></marker></defs><g class="ctxgraph-edges"></g></svg>
      <div class="ctxgraph-nodes"></div>

      <div class="ctxgraph-zoom">${action('out', 'Zoom out', '−')}<output aria-label="Zoom level">100%</output>${action('in', 'Zoom in', '+')}${action('fit', 'Fit to view', SVG_MAPFIT, 'Fit to view')}</div>
    </div>
    <div class="ctxgraph-footer"><div class="ctxgraph-legend"><span><i class="ctxgraph-topic-key"></i>Topic</span><span><i class="ctxgraph-note-key"></i>Material</span><span><i class="ctxgraph-person-key"></i>Person</span><span><i class="ctxgraph-relationship-key"></i>Relationship</span><span>Task</span><span>Table</span><span>Agent</span></div><span class="ctxgraph-count"></span></div>
    <div class="ctxgraph-reader" hidden></div><div class="ctxgraph-sr" role="status" aria-live="polite"></div>
  </div>`;
  const [root, canvas, svg, layer, reader, search, results, links, status, edgeLayer, zoomLevel] = [".ctxgraph", ".ctxgraph-canvas", ".ctxgraph-network",
    ".ctxgraph-nodes", ".ctxgraph-reader", "input[type=search]", ".ctxgraph-results", ".ctxgraph-links input", "[role=status]", ".ctxgraph-edges", ".ctxgraph-zoom output"]
    .map(selector => el.querySelector(selector));
  root.querySelector(".ctxgraph-count").textContent = `${nodes.length} nodes · ${graph.edges.length} edges`;
  const pairs = new Map();   // parallel edges fan out
  const pairOf = e => [e.source, e.target].sort().join('|');
  for (const e of graph.edges) {
    const pair = pairOf(e);
    if (!pairs.has(pair)) pairs.set(pair, []);
    pairs.get(pair).push(e.id);
  }
  const edges = graph.edges.map(e => {
    const siblings = pairs.get(pairOf(e));
    const path = svgEl("path", {class: `ctxgraph-edge ${e.kind}`, "data-edge": e.id, "marker-end": `url(#${arrowId})`});
    edgeLayer.append(path);
    return {...e, el: path, index: siblings.indexOf(e.id), count: siblings.length};
  });
  const measure = document.createElement("canvas").getContext("2d");
  const measureLabels = () => nodes.forEach(n => {
    measure.font = "500 12px Inter, sans-serif";
    n.labelW = Math.min(132, Math.max(...n.lines.map(line => measure.measureText(line).width))) + 2;
    n.labelH = n.lines.length * 16;
  });
  for (const n of nodes) {
    n.radius = n.kind === "topic" ? 13 : n.kind === "person" ? 9 : 6;
    const button = document.createElement("button"), dot = document.createElement("span"), label = document.createElement("span");
    button.type = "button";
    button.className = `ctxgraph-node ${String(n.kind).replace(/[^a-zA-Z0-9_-]/g, '-')}`;
    button.dataset.node = n.id;
    button.style.setProperty("--node-color", n.color);
    button.style.setProperty("--node-size", `${n.radius * 2}px`);
    button.setAttribute("aria-label", `${n.label}, ${n.kind}`);
    button.title = n.label;
    dot.className = "ctxgraph-dot";
    label.className = "ctxgraph-label";
    for (const part of [dot, label]) part.setAttribute("aria-hidden", "true");
    n.lines = mapWrap(String(n.label).replace(/(\S{19})/g, "$1 "), 20, 2);
    label.textContent = n.lines.join("\n");
    button.append(dot, label);
    layer.append(button);
    n.el = button; n.labelEl = label;
  }
  measureLabels();
  // only coordinates and selection are stored, never context text
  function save() {
    if (!opts.storageKey || !width || !height) return;
    const positions = Object.fromEntries(nodes.map(n => [n.id, {x: n.x, y: n.y}]));
    try {
      ls(opts.storageKey, JSON.stringify({positions, selected, camera: {k: camera.k, cx: (width / 2 - camera.x) / camera.k, cy: (height / 2 - camera.y) / camera.k}}));
    } catch (_) {}
  }
  function schedule() { if (!destroyed && !frame) frame = requestAnimationFrame(() => { frame = 0; if (!destroyed) draw(); }); }
  function update() { schedule(); clearTimeout(saveTimer); saveTimer = setTimeout(save, 250); }
  function centre(n) { camera.x = width / 2 - n.x * camera.k; camera.y = height / 2 - n.y * camera.k; }
  // greedy placement over a screen-space grid; selected and linked nodes first
  function placeLabels() {
    const cells = new Map(), size = 160;
    const visit = (b, run) => {
      for (let x = Math.floor(b.x / size); x <= Math.floor((b.x + b.w) / size); x++) for (let y = Math.floor(b.y / size); y <= Math.floor((b.y + b.h) / size); y++) run(`${x},${y}`);
    };
    const reserve = b => visit(b, key => { if (!cells.has(key)) cells.set(key, []); cells.get(key).push(b); });
    const overlap = (a, b) => a.x < b.x + b.w + 3 && a.x + a.w + 3 > b.x && a.y < b.y + b.h + 3 && a.y + a.h + 3 > b.y;
    const collisions = b => {
      const hits = new Set();
      visit(b, key => { for (const other of cells.get(key) || []) if (overlap(b, other)) hits.add(other); });
      return hits.size;
    };
    const shown = nodes.filter(n => isVisible(n) && n.sx > -30 && n.sx < width + 30 && n.sy > -30 && n.sy < height + 30);
    for (const n of shown) reserve({x: n.sx - n.radius - 3, y: n.sy - n.radius - 3, w: n.radius * 2 + 6, h: n.radius * 2 + 6});
    const priority = n => n.id === selected ? 0 : neighbors.has(n.id) ? 1 : n.id === graph.rootId ? 2 : n.kind === "topic" ? 3 : 4;
    shown.sort((a, b) => priority(a) - priority(b) || degrees.get(b.id) - degrees.get(a.id));
    for (const n of shown) {
      const w = n.labelW, h = n.labelH, gap = n.radius + 8, right = gap, left = -w - gap, above = -gap - h;
      let best = null;
      for (const [dx, dy] of [[right, -h / 2], [left, -h / 2], [-w / 2, gap], [-w / 2, above], [right, gap], [left, above], [right, above], [left, gap]]) {
        const b = {x: n.sx + dx, y: n.sy + dy, w, h};
        const cost = collisions(b) + (b.x < 8 || b.y < 8 || b.x + w > width - 8 || b.y + h > height - 55 ? 8 : 0);
        if (!best || cost < best.cost) best = {...b, cost, dx, dy};
        if (!cost) break;
      }
      Object.assign(n.labelEl.style, {left: `${22 + best.dx}px`, top: `${22 + best.dy}px`, width: `${w}px`, visibility: best.cost && n.id !== selected ? "hidden" : "visible"});
      if (!best.cost || n.id === selected) reserve(best);
    }
  }
  function draw() {
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    for (const n of nodes) {
      n.el.hidden = !isVisible(n);
      n.sx = n.x * camera.k + camera.x; n.sy = n.y * camera.k + camera.y;
      n.el.style.left = `${n.sx}px`; n.el.style.top = `${n.sy}px`;
      n.el.classList.toggle("selected", selected === n.id);
      n.el.classList.toggle("neighbor", neighbors.has(n.id));
      n.el.classList.toggle("dim", !!selected && selected !== n.id && !neighbors.has(n.id));
      n.el.setAttribute("aria-pressed", String(selected === n.id));
    }
    for (const e of edges) {
      const a = byId.get(e.source), b = byId.get(e.target);
      if (a === b) {
        const r = a.radius + 32 + e.index * 18;
        e.el.setAttribute('d', `M${a.sx - a.radius} ${a.sy} C${a.sx - r * 2} ${a.sy - r * 2} ${a.sx + r * 2} ${a.sy - r * 2} ${a.sx + a.radius} ${a.sy}`);
      } else {
        const dx = b.sx - a.sx, dy = b.sy - a.sy, length = Math.hypot(dx, dy) || 1;
        const offset = (e.index - (e.count - 1) / 2) * 30 * (e.source < e.target ? 1 : -1);
        const control = {sx: (a.sx + b.sx) / 2 - dy / length * offset, sy: (a.sy + b.sy) / 2 + dx / length * offset};
        const from = ctxGraphAnchor(a, control), to = ctxGraphAnchor(b, control);
        e.el.setAttribute('d', `M${from.x} ${from.y} Q${control.sx} ${control.sy} ${to.x} ${to.y}`);
      }
      const hot = e.source === selected || e.target === selected;
      e.el.classList.toggle("hot", !!selected && hot);
      e.el.classList.toggle("faded", !!selected && !hot);
      e.el.style.display = isVisible(a) && isVisible(b) && (hot || links.checked) ? "" : "none";
    }
    placeLabels();
    zoomLevel.textContent = `${Math.round(camera.k * 100)}%`;
  }
  function showReader() {
    neighbors = new Set();
    if (!selected) { reader.hidden = true; return; }
    const n = byId.get(selected), own = graph.edges.filter(e => e.source === selected || e.target === selected);
    for (const e of own) neighbors.add(e.source === selected ? e.target : e.source);
    reader.hidden = false;
    const kind = n.kind[0].toUpperCase() + n.kind.slice(1);
    const relation = edge => {
      const out = edge.source === selected, other = byId.get(out ? edge.target : edge.source);
      return `<div class="ctxgraph-relation"><div>${esc((out ? n : other).label)} &rarr; <strong>${esc(contextRoleLabel(edge.role || edge.kind))}</strong> &rarr; ${esc((out ? other : n).label)}</div>${edge.context ? `<p>${esc(edge.context)}</p>` : ''}<button type="button" class="quiet" data-select="${esc(other.id)}">${esc(other.label)}</button>${edge.created_at ? `<small>Created ${esc(workDate(edge.created_at))} · Edited ${esc(workDate(edge.updated_at))}</small>` : ''}</div>`;
    };
    reader.innerHTML = `<div class="ctxgraph-reader-head"><div><div class="ctxgraph-kind">${esc(kind)}</div><h3>${esc(n.label)}</h3></div>${action('clear', 'Close selection', '×')}</div>
      ${n.tip ? `<p>${esc(n.tip)}</p>` : ""}<div class="ctxgraph-reader-actions">${n.item || n.path != null ? `<button type="button" class="ctxgraph-open" data-action="open">Open ${esc(kind.toLowerCase())} →</button>` : ""}<span>${neighbors.size} connection${neighbors.size === 1 ? "" : "s"}</span></div>
      <div class="ctxgraph-relations">${own.map(relation).join('')}</div><div class="ctxgraph-reviews"></div>`;
    opts.onSelect?.(n, reader.querySelector('.ctxgraph-reviews'));
    status.textContent = `${n.label}, ${neighbors.size} connections`;
  }
  function select(id, recentre = false) {
    selected = byId.has(id) ? id : null;
    showReader();
    results.hidden = true; search.value = "";
    if (recentre && selected) centre(byId.get(selected));
    if (!selected) status.textContent = "Selection cleared";
    update();
  }
  function zoom(factor, x = width / 2, y = height / 2) {
    const k = clampZoom(camera.k * factor), ratio = k / camera.k;
    camera.x = x - (x - camera.x) * ratio; camera.y = y - (y - camera.y) * ratio; camera.k = k;
    update();
  }
  function fit() {
    const shown = nodes.filter(isVisible);
    if (!shown.length) return;
    const xs = shown.map(n => n.x), ys = shown.map(n => n.y);
    const x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(...ys), y1 = Math.max(...ys);
    camera.k = Math.max(minZoom, Math.min(1.25, Math.max(60, width - 160) / Math.max(1, x1 - x0), Math.max(60, height - 155) / Math.max(1, y1 - y0)));
    camera.x = (width - (x0 + x1) * camera.k) / 2; camera.y = (height - 35 - (y0 + y1) * camera.k) / 2;
    update();
  }

  for (const input of root.querySelectorAll('[data-kind]')) listen(input, 'change', () => {
    if (input.checked) shownTypes.add(input.dataset.kind);
    else shownTypes.delete(input.dataset.kind);
    ls('ctxgraph-types-v4', JSON.stringify({shown: [...shownTypes], known: [...knownTypes]}));
    fit(); schedule();
  });

  const pointers = new Map();
  let drag = null, pinch = null, suppressClick = false;
  const point = e => { const box = canvas.getBoundingClientRect(); return {x: e.clientX - box.left, y: e.clientY - box.top}; };
  const span = () => {
    const [a, b] = [...pointers.values()];
    return {distance: Math.hypot(a.x - b.x, a.y - b.y), x: (a.x + b.x) / 2, y: (a.y + b.y) / 2};
  };
  listen(canvas, "pointerdown", e => {
    if (e.button !== 0 || e.target.closest(".ctxgraph-zoom")) return;
    const p = point(e);
    pointers.set(e.pointerId, p); canvas.setPointerCapture(e.pointerId); suppressClick = false;
    if (pointers.size === 2) {
      const two = span();
      pinch = {distance: two.distance, k: camera.k, wx: (two.x - camera.x) / camera.k, wy: (two.y - camera.y) / camera.k};
      drag = null; suppressClick = true;
      return;
    }
    const button = e.target.closest("[data-node]");
    drag = {id: e.pointerId, start: p, last: p, node: button && byId.get(button.dataset.node), moved: false};
    canvas.classList.add("dragging");
  });
  listen(canvas, "pointermove", e => {
    if (!pointers.has(e.pointerId)) return;
    const p = point(e);
    pointers.set(e.pointerId, p);
    if (pinch && pointers.size === 2) {
      const two = span();
      camera.k = clampZoom(pinch.k * two.distance / Math.max(1, pinch.distance));
      camera.x = two.x - pinch.wx * camera.k; camera.y = two.y - pinch.wy * camera.k;
      update();
      return;
    }
    if (!drag || drag.id !== e.pointerId) return;
    if (Math.hypot(p.x - drag.start.x, p.y - drag.start.y) > 4) drag.moved = true;
    if (drag.moved) {
      const dx = p.x - drag.last.x, dy = p.y - drag.last.y;
      if (drag.node) { drag.node.x += dx / camera.k; drag.node.y += dy / camera.k; }
      else { camera.x += dx; camera.y += dy; }
      suppressClick = true;
      update();
    }
    drag.last = p;
  });
  const release = id => { if (canvas.hasPointerCapture(id)) canvas.releasePointerCapture(id); };
  for (const name of ["pointerup", "pointercancel", "lostpointercapture"]) listen(canvas, name, e => {
    if (!pointers.has(e.pointerId)) return;
    if (name === "pointerup" && drag && !drag.moved) select(drag.node ? drag.node.id : null);
    pointers.delete(e.pointerId); drag = pinch = null;
    release(e.pointerId);
    canvas.classList.remove("dragging");
  });
  listen(canvas, "wheel", e => {
    e.preventDefault();
    const p = point(e);
    zoom(Math.exp(-e.deltaY * (e.deltaMode === 1 ? .025 : .0015)), p.x, p.y);
  }, {passive: false});
  const copy = button => {
    const text = ctxGraphMermaid(graph);
    copyFrom(button, text).then(copied => {
      if (!copied && !destroyed) modal({title: "Context graph · Mermaid", body: `<pre>${esc(text)}</pre>`, width: 620});
    });
  };
  listen(root, "click", e => {
    const b = e.target.closest("button");
    if (!b) return;
    const {node, select: target, action: name} = b.dataset;
    if (node) { if (e.detail === 0 && !suppressClick) select(node); suppressClick = false; }
    else if (target) { select(target, true); byId.get(target).el.focus({preventScroll: true}); }
    else if (name === "in") zoom(1.22);
    else if (name === "out") zoom(1 / 1.22);
    else if (name === "fit") fit();
    else if (name === "clear") { const n = byId.get(selected); select(null); (n ? n.el : canvas).focus({preventScroll: true}); }
    else if (name === "open" && selected && opts.onOpen) opts.onOpen(byId.get(selected));
    else if (name === "copy") copy(b);
  });
  listen(canvas, "keydown", e => {
    const button = e.target.closest("[data-node]"), n = button && byId.get(button.dataset.node);
    const delta = {ArrowLeft: [-30, 0], ArrowRight: [30, 0], ArrowUp: [0, -30], ArrowDown: [0, 30]}[e.key];
    const run = {"+": () => zoom(1.22), "=": () => zoom(1.22), "-": () => zoom(1 / 1.22), Escape: () => select(null), 0: fit}[e.key];
    if (delta) {
      e.preventDefault();
      if (n && e.altKey) { n.x += delta[0] / camera.k; n.y += delta[1] / camera.k; }   // Alt+arrows move the focused node
      else { camera.x -= delta[0]; camera.y -= delta[1]; }
      update();
    } else if (run) { e.preventDefault(); run(); }
    suppressClick = false;
  });
  listen(layer, "focusin", e => {
    const b = e.target.closest("[data-node]"), n = b && byId.get(b.dataset.node);
    if (n && (n.sx < 30 || n.sx > width - 30 || n.sy < 30 || n.sy > height - 55)) { centre(n); schedule(); }
  });
  listen(links, "change", () => { ls("ctxgraph-links", links.checked ? "1" : "0"); schedule(); });
  listen(search, "input", () => {
    const q = search.value.trim().toLowerCase();
    results.hidden = !q;
    if (!q) return;
    const matches = nodes.filter(n => `${n.label} ${n.path || ""} ${n.role || ""} ${n.tip}`.toLowerCase().includes(q));
    results.innerHTML = `<div class="ctxgraph-result-count">${matches.length} matching nodes${matches.length > 12 ? " · first 12 shown" : ""}</div>` +
      matches.slice(0, 12).map(n => `<button type="button" data-select="${esc(n.id)}">${esc(n.label)}<span>${esc(n.kind)}</span></button>`).join("");
    status.textContent = `${matches.length} matching nodes`;
  });
  listen(search, "keydown", e => {
    if (e.key === "Escape") { search.value = ""; results.hidden = true; }
    if (results.hidden || (e.key !== "Enter" && e.key !== "ArrowDown")) return;
    e.preventDefault();
    results.querySelector("button")?.[e.key === "Enter" ? "click" : "focus"]();
  });
  listen(root, "keydown", e => {
    if (e.key === "Escape") results.hidden = true;
    if (e.key === "Tab") e.stopPropagation();   // the app uses Tab as a navigation chord; keep native focus order here
  });
  const resize = () => {
    if (destroyed) return;
    const w = canvas.clientWidth, h = canvas.clientHeight;
    if (!w || !h || (w === width && h === height)) return;
    const first = !width;
    camera.x += (w - width) / 2; camera.y += (h - height) / 2; width = w; height = h;
    if (first) {
      const c = saved.camera;
      if (c && Number.isFinite(c.cx) && Number.isFinite(c.cy) && c.k >= minZoom && c.k <= maxZoom) {
        camera.k = c.k; camera.x = width / 2 - c.cx * c.k; camera.y = height / 2 - c.cy * c.k;
      } else fit();
    }
    schedule();
  };
  const observer = new ResizeObserver(resize);
  observer.observe(canvas);
  document.fonts?.ready.then(() => { if (!destroyed) { measureLabels(); schedule(); } });
  listen(window, "pagehide", save);
  showReader(); resize();
  return {fit, destroy() {
    if (destroyed) return;
    destroyed = true;
    clearTimeout(saveTimer); cancelAnimationFrame(frame); save(); observer.disconnect(); abort.abort();
    for (const id of pointers.keys()) release(id);
    pointers.clear();
  }};
}
