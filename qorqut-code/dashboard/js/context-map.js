// Every record and link on a canvas with the vendored force-graph; offers what the board of explorer-chart.js does.
const CMAP_KEY = [['person', 'People'], ['company', 'Companies'], ['subject', 'Topics, products, projects'], ['note', 'Notes and other'], ['agent', 'Agents']];
const cmapLook = kind => kind === 'person' || kind === 'company' || kind === 'agent' ? kind : kind === 'note' || kind === 'other' ? 'note' : 'subject';
// CMAP_HUBS records have an icon from the start; the two zooms are where all show a name, and an icon
const CMAP_HUBS = 24, CMAP_NAMED = 1.6, CMAP_ICONS = 2.6, CMAP_TICKS = 140, CMAP_FEW_TICKS = 40;
const cmapKept = new Map();   // id -> [x, y] where each record last stood

// on: {pick(id), moved(), camera({z}), empty(), ready()}
function contextMap(host, on) {
  const nodes = new Map(), shapes = new Map(), stage = host.parentElement;
  let graph = null, colours = {}, picked = null, hover = null, lit = new Set(), links = [], pulled = [], waiting = false;
  // the pane may use CSS zoom; the canvas undoes it so pointer and drawing share pixels
  const scale = () => stage.getBoundingClientRect().width / stage.clientWidth || 1;
  const redraw = () => graph?.zoom(graph.zoom());
  const size = node => node.kind === 'agent' ? 4.5 : 1.7 + Math.min(7, Math.sqrt(node.count) * .8);
  const iconic = (node, zoom) => node.rank <= CMAP_HUBS || zoom >= CMAP_ICONS;
  const reach = (node, zoom) => iconic(node, zoom) ? Math.max(size(node) * 1.5, 9 / zoom) : Math.max(size(node), Math.min(2.1, Math.max(1.2, zoom * 5)) / zoom);
  const disc = (pen, node, radius) => { pen.beginPath(); pen.arc(node.x, node.y, radius, 0, 2 * Math.PI); };
  const touches = link => link.source.id === picked || link.target.id === picked;

  function readColours() {
    const style = getComputedStyle(host), of = name => style.getPropertyValue(name).trim();
    colours = {bg: of('--bg'), fg: of('--fg'), fg2: of('--fg-2'), line: of('--cmap-line'), faint: of('--cmap-faint'), sans: of('--sans') || 'sans-serif',
      ...Object.fromEntries(CMAP_KEY.map(([look]) => [look, of('--cmap-' + look)]))};
  }
  // the board's icon as one canvas path
  function shape(kind) {
    if (shapes.has(kind)) return shapes.get(kind);
    const template = document.createElement('template'), path = new Path2D();
    template.innerHTML = explorerChart.icon(kind);
    for (const part of template.content.firstElementChild.children) {
      const value = name => Number(part.getAttribute(name));
      if (part.tagName !== 'circle') { path.addPath(new Path2D(part.getAttribute('d'))); continue; }
      const ring = new Path2D();
      ring.arc(value('cx'), value('cy'), value('r'), 0, 2 * Math.PI);
      path.addPath(ring);
    }
    shapes.set(kind, path);
    return path;
  }
  function drawNode(node, pen, zoom) {
    const r = reach(node, zoom), colour = colours[cmapLook(node.kind)];
    if (node.id === picked || node === hover) {
      disc(pen, node, r * 1.25 + 3 / zoom);
      pen.fillStyle = colours.bg; pen.fill();
      pen.lineWidth = 1.4 / zoom; pen.strokeStyle = colours.fg; pen.stroke();
    }
    if (!iconic(node, zoom)) {
      disc(pen, node, r);
      pen.fillStyle = colour; pen.fill();
      return;
    }
    const k = r * 2.3 / 290;
    pen.save();
    pen.translate(node.x, node.y); pen.scale(k, k); pen.translate(-200, -155);
    pen.lineWidth = 1.4 / zoom / k; pen.lineJoin = pen.lineCap = 'round'; pen.fillStyle = colours.bg; pen.strokeStyle = colour;
    pen.fill(shape(node.kind)); pen.stroke(shape(node.kind));
    pen.restore();
  }
  // most important first; a name that would run into another or into an icon waits for more room
  function drawNames(pen, zoom) {
    const all = [...nodes.values()].filter(node => node.x !== undefined), taken = [];
    const from = graph.screen2GraphCoords(-60, -30), to = graph.screen2GraphCoords(graph.width() + 60, graph.height() + 30);
    const hot = node => node.id === picked || node === hover ? 2 : lit.has(node.id) ? 1 : 0;
    const wanted = all.filter(node => (hot(node) || zoom >= CMAP_NAMED || node.rank < CMAP_HUBS * 2 * Math.max(1, zoom * zoom))
      && node.x > from.x && node.x < to.x && node.y > from.y && node.y < to.y).sort((a, b) => hot(b) - hot(a) || a.rank - b.rank).slice(0, 260);
    for (const node of all.filter(node => iconic(node, zoom))) {
      const r = reach(node, zoom);
      taken.push([node.x - r, node.y - r, node.x + r, node.y + r, node]);
    }
    pen.textAlign = 'center'; pen.textBaseline = 'top'; pen.lineJoin = 'round';
    for (const node of wanted) {
      const heat = hot(node), big = node.rank < 6 || heat === 2, high = (big ? 13 : 11.5) / zoom;
      pen.font = `${big ? 600 : 450} ${high}px ${colours.sans}`;
      const text = heat === 2 || node.name.length < 27 ? node.name : node.name.slice(0, 25).trimEnd() + '…';
      const half = pen.measureText(text).width / 2 + 2 / zoom, away = reach(node, zoom) + 3 / zoom;
      const boxAt = top => [node.x - half, top, node.x + half, top + high * 1.15];
      const free = box => !taken.some(other => other[4] !== node && box[0] < other[2] && box[2] > other[0] && box[1] < other[3] && box[3] > other[1]);
      // below the record, else above it
      let box = boxAt(node.y + away);
      if (heat !== 2 && !free(box)) {
        box = boxAt(node.y - away - high * 1.15);
        if (!free(box)) continue;
      }
      taken.push(box);
      pen.lineWidth = 3.5 / zoom; pen.strokeStyle = colours.bg; pen.strokeText(text, node.x, box[1]);
      pen.fillStyle = big || node.rank < CMAP_HUBS || heat ? colours.fg : colours.fg2;
      pen.fillText(text, node.x, box[1]);
    }
  }

  // a weak pull to the middle keeps islands close
  const pull = Object.assign(alpha => {
    for (const node of pulled) {
      const k = (node.links ? .055 : .085) * alpha;
      node.vx -= node.x * k; node.vy -= node.y * k;
    }
  }, {initialize: list => { pulled = list; }});
  function begin() {
    host.replaceChildren();
    graph = ForceGraph()(host).backgroundColor('rgba(0,0,0,0)').nodeId('id').nodeLabel(() => '').linkLabel(() => '')
      .nodeCanvasObject(drawNode)
      .nodePointerAreaPaint((node, colour, pen, zoom) => { pen.fillStyle = colour; disc(pen, node, Math.max(reach(node, zoom), 7 / zoom)); pen.fill(); })
      .linkColor(link => touches(link) ? colours.fg : link.agent ? colours.faint : colours.line)
      .linkWidth(link => touches(link) ? 1 : .7)
      .linkPointerAreaPaint(() => {})
      .onRenderFramePost(drawNames)
      .onNodeHover(node => { hover = node || null; host.style.cursor = node ? 'pointer' : ''; redraw(); })
      .onNodeClick(node => on.pick(node.id)).onBackgroundClick(() => on.empty())
      .enableNodeDrag(!matchMedia('(pointer: coarse)').matches).onNodeDragEnd(node => { cmapKept.set(node.id, [node.x, node.y]); on.moved(); })
      .onEngineStop(settled)
      .onZoom(({k}) => on.camera({z: k})).minZoom(.08).maxZoom(8).cooldownTicks(0);
    graph.d3Force('charge').strength(node => node.links ? -34 : -16).distanceMax(2000);
    graph.d3Force('center', null);
    graph.d3Force('pull', pull);
    // agent links are faint and only hold records linked to nothing else
    graph.d3Force('link').distance(link => link.agent ? 34 : 24)
      .strength(link => link.agent ? (link.lone ? .25 : 0) : 1 / Math.min(link.source.count || 1, link.target.count || 1));
  }
  // once laid out every record is pinned
  function settled() {
    if (!waiting) return;
    waiting = false;
    for (const node of nodes.values()) { node.fx = node.x; node.fy = node.y; cmapKept.set(node.id, [node.x, node.y]); }
    on.ready();
  }
  // held: {id: [x, y]} places the owner arranged
  function show(store, held = {}) {
    readColours();
    if (!graph) begin();
    // agents link to nearly everything, so they rank last
    const records = [...store.records.values()].sort((a, b) => (a.kind === 'agent') - (b.kind === 'agent') || b.count - a.count || b.links.size - a.links.size);
    for (const id of nodes.keys()) if (!store.records.has(id)) nodes.delete(id);
    let fresh = 0;
    records.forEach((record, rank) => {
      let node = nodes.get(record.id);
      if (!node) {
        node = {id: record.id};
        nodes.set(record.id, node);
        const spot = held[record.id] || cmapKept.get(record.id);
        if (spot) [node.fx, node.fy] = [node.x, node.y] = spot;
        else {
          fresh++;
          const near = [...record.links.keys()].map(id => nodes.get(id)).find(other => other?.x !== undefined);
          if (near) { node.x = near.x + (fresh % 7) * 4 - 12; node.y = near.y + 20 + (fresh % 5) * 4; }
        }
      }
      Object.assign(node, {name: record.name, kind: record.kind, count: record.count, links: record.links.size, rank: record.kind === 'agent' ? CMAP_HUBS : rank});
    });
    links = [];
    for (const record of records) for (const id of record.links.keys()) {
      if (record.id >= id) continue;
      const other = store.records.get(id), agents = [record, other].filter(end => end.kind === 'agent').length;
      links.push({source: record.id, target: id, agent: agents > 0, lone: agents === 1 && !(record.kind === 'agent' ? other : record).count});
    }
    fitSize();
    waiting = true;
    graph.warmupTicks(!fresh ? 0 : fresh === nodes.size ? CMAP_TICKS : CMAP_FEW_TICKS).graphData({nodes: records.map(record => nodes.get(record.id)), links});
    pick(picked);
  }
  function fitSize() {
    if (!graph || !stage.clientWidth) return;
    const k = scale();
    host.style.zoom = String(1 / k);
    graph.width(Math.round(stage.clientWidth * k)).height(Math.round(stage.clientHeight * k));
  }
  const fit = () => { if (graph) { fitSize(); graph.zoomToFit(0, 26); } };
  const at = id => { const node = nodes.get(id); return node && node.x !== undefined ? node : null; };
  function boxOf(id) {
    const node = at(id);
    if (!node || !graph) return null;
    const k = scale(), spot = graph.graph2ScreenCoords(node.x, node.y), r = reach(node, graph.zoom()) * graph.zoom() * 1.25 + 4;
    return {x: spot.x / k, top: (spot.y - r) / k, bottom: (spot.y + r) / k};
  }
  // `centre` also zooms in far enough to read the surroundings
  function reveal(id, centre = false) {
    const node = at(id), box = boxOf(id);
    if (!node || !box) return;
    if (!centre && box.x > 60 && box.x < stage.clientWidth - 60 && box.top > 30 && box.bottom < stage.clientHeight * .6) return;
    if (centre && graph.zoom() < 1.3) graph.zoom(1.3, 0);
    graph.centerAt(node.x, node.y + graph.height() * .2 / graph.zoom(), 0);   // above middle, leaving room for the list
  }
  function pick(id) {
    picked = id;
    lit = new Set(id ? links.flatMap(link => {
      const a = link.source.id ?? link.source, b = link.target.id ?? link.target;
      return a === id ? [b] : b === id ? [a] : [];
    }) : []);
    redraw();
  }
  const look = new MutationObserver(() => { readColours(); redraw(); });
  look.observe(document.documentElement, {attributes: true, attributeFilter: ['data-theme']});
  return {show, fit, reveal, pick, boxOf, fitSize, zoomBy: by => graph?.zoom(graph.zoom() * by, 0), hang: (list, id) => explorerChart.hang(list, boxOf(id)),
    places: () => nodes,
    reset() { nodes.clear(); cmapKept.clear(); },
    dispose() { look.disconnect(); graph?.pauseAnimation(); graph?._destructor?.(); graph = null; }};
}
