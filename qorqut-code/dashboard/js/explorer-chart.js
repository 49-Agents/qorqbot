// The Explorer's chart, without its reads: what stands on it (`model`), where (`places`), and the board that draws it (`board`).
// Every Project, subproject and Story is a node under the one it belongs to; their Tasks are the node's list.
// The Context graph (js/context-brain.js) stands on the same board with nodes of its own.
// `model` and `places` are pure (tests/explorer-chart.test.js); `board` needs a page.
const explorerChart = (() => {
  // ---------------------------------------------------------------- what stands on it
  const closed = task => task.status === 'done' || task.status === 'cancelled';
  const later = (task, now = Date.now()) => !!task.snoozed_until && Date.parse(task.snoozed_until) > now;
  // A Task of the owner's own, or one that waits for the owner's answer. What is snoozed does not ask yet.
  const asks = (task, now) => !later(task, now) && !!(task.user_needed || task.input_needed);
  const stage = task => task.work_status || task.status;
  const STAGE_ORDER = {working: 0, in_progress: 0, open: 1, needs_input: 1};

  function compare(a, b, now) {
    return (asks(b, now) - asks(a, now)) || String(a.due || '9').localeCompare(String(b.due || '9'))
      || (STAGE_ORDER[stage(a)] ?? 2) - (STAGE_ORDER[stage(b)] ?? 2) || String(a.title || '').localeCompare(String(b.title || ''));
  }

  // The rows of one node: a Task's own Tasks right after it, then what is put off until later, then a Story's finished ones.
  function rowsOf(tasks, story, now) {
    const here = new Set(tasks.map(task => task.id)), below = new Map();
    for (const task of tasks) {
      const parent = here.has(task.parent_id) ? task.parent_id : null;
      below.set(parent, [...(below.get(parent) || []), task]);
    }
    const rows = [];
    // A Task stands under its own parent only where that parent is the row above: not when the parent alone is put off.
    const add = (parent, above) => {
      const list = below.get(parent) || [];
      below.delete(parent);
      for (const task of list.sort((a, b) => compare(a, b, now))) {
        const fold = later(task, now) ? 'Later' : '';
        rows.push({task, under: above === fold, fold, asks: asks(task, now)});
        add(task.id, fold);
      }
    };
    add(null, null);
    if (story && asks(story, now)) rows.unshift({task: story, under: false, fold: '', asks: true, own: true});
    for (const child of story?.children || []) if (closed(child)) rows.push({task: child, under: false, fold: 'Done', asks: false});
    return [...rows.filter(row => !row.fold), ...rows.filter(row => row.fold === 'Later'), ...rows.filter(row => row.fold === 'Done')];
  }

  // projects: [{id, slug, name, parent}] in the owner's order, parent a project id or null. tasks: Map(scope -> unfinished Tasks),
  // the scope '' for Global. Returns Map(id -> node) in the order of the tree; `all` false leaves out what has nothing open.
  function model(projects, tasks, {all = true, now = Date.now()} = {}) {
    const nodes = new Map(), under = new Map(), slugs = new Map(projects.map(project => [project.id, project.slug]));
    const put = (node, parent) => {
      nodes.set(node.id, {...node, parent, tasks: []});
      under.set(node.id, []);
    };
    put({id: 'global', kind: 'global', scope: '', title: 'Global'}, null);
    for (const project of projects) put({id: 'p:' + project.slug, kind: 'project', scope: project.slug, title: project.name || project.slug, project},
      slugs.has(project.parent) && project.parent !== project.id ? 'p:' + slugs.get(project.parent) : null);
    for (const [scope, list] of tasks) {
      const home = scope ? 'p:' + scope : 'global';
      if (!nodes.has(home)) continue;
      const byId = new Map(list.map(task => [task.id, task]));
      // The nearest Story above a Task, however deep the Task lies.
      const storyOf = task => {
        const seen = new Set([task.id]);
        for (let at = byId.get(task.parent_id); at && !seen.has(at.id); at = byId.get(at.parent_id)) {
          if (at.task_type === 'story') return at.id;
          seen.add(at.id);
        }
        return null;
      };
      const idOf = id => id ? `t:${scope}:${id}` : home;
      for (const task of list) if (task.task_type === 'story') put({id: idOf(task.id), kind: 'story', scope, title: task.title || 'Untitled story', task}, idOf(storyOf(task)));
      for (const task of list) if (task.task_type !== 'story') nodes.get(idOf(storyOf(task))).tasks.push(task);
    }
    // A parent that would close a circle is not followed.
    for (const node of nodes.values()) {
      const seen = new Set([node.id]);
      let at = node.parent;
      while (at && !seen.has(at)) { seen.add(at); at = nodes.get(at).parent; }
      if (at === node.id) node.parent = null;
      if (node.parent) under.get(node.parent).push(node.id);
    }
    for (const node of nodes.values()) {
      const active = node.tasks.filter(task => !later(task, now));
      node.rows = rowsOf(node.tasks, node.task, now);
      node.open = active.length;
      node.asks = active.filter(task => asks(task, now)).length + (node.task && asks(node.task, now) ? 1 : 0);
      const put_off = node.tasks.length - active.length, done = node.rows.filter(row => row.fold === 'Done').length;
      const said = [node.open ? `${node.open} open` : put_off ? `${put_off} for later` : '', done ? `${done}${node.task.children_has_more ? '+' : ''} done` : ''].filter(Boolean);
      node.away = !!node.task && later(node.task, now) && !node.open;
      node.sub = node.away ? 'Later' : said.join(', ') || (node.task ? 'No tasks' : 'Nothing open');
      // A Story counts as open work itself, unless it is put off.
      node.busy = node.kind === 'story' ? !node.away : node.open > 0;
    }
    // Something is alive when it, or anything under it, has open work.
    const order = id => under.get(id).sort((a, b) => (nodes.get(a).kind === 'story') - (nodes.get(b).kind === 'story') || nodes.get(a).away - nodes.get(b).away);
    const shown = new Map();
    const visit = id => {
      const node = nodes.get(id);
      const at = shown.size;
      shown.set(id, node);
      let alive = node.busy;
      for (const child of order(id)) alive = visit(child) || alive;
      node.quiet = !alive;
      if (!all && !alive) for (const key of [...shown.keys()].slice(at)) shown.delete(key);
      return alive;
    };
    for (const node of [...nodes.values()].filter(item => !item.parent)) visit(node.id);
    for (const node of shown.values()) node.big = !node.parent && [...shown.values()].some(other => other.parent === node.id);
    return shown;
  }

  // ---------------------------------------------------------------- where it stands
  const CELL_W = 152, CELL_H = 154, LEVEL = 48, BIG = 18, MARGIN = 26, READ = .66, MOST = 1.1;
  const UP = 24, HALF = CELL_W / 2;      // a node's own room above and beside its centre

  // `count` leaves in rows of at most `across`; every second row stands half a cell off, so that a line passes between two of the row above.
  function rows(count, across) {
    const lines = Math.ceil(count / across), sizes = Array.from({length: lines}, (_, i) => Math.floor(count / lines) + (i < count % lines ? 1 : 0));
    return sizes.flatMap((n, r) => Array.from({length: n}, (_, i) => ({row: r, x: (i - (n - 1) / 2 + ((sizes[0] - n + r) % 2) / 2) * CELL_W})));
  }
  // Blocks next to each other, each as far left as it can go without touching those before it.
  function beside(blocks) {
    const out = new Map();
    for (const block of blocks) {
      let shift = 0;
      if (out.size) {
        shift = -Infinity;
        for (const a of out.values()) for (const b of block.values()) if (Math.abs(a.y - b.y) < CELL_H) shift = Math.max(shift, a.x + CELL_W - b.x);
        if (shift === -Infinity) shift = 0;
      }
      for (const [id, at] of block) out.set(id, {...at, x: at.x + shift});
    }
    return out;
  }
  const span = block => { const xs = [...block.values()].map(at => at.x); return [Math.min(...xs), Math.max(...xs)]; };

  // Places for a whole chart in a view of `width` by `height`: Map(id -> {x, y, bend}). `bend` is the top of the level a node
  // hangs from: its line runs sideways above that height and straight down from there.
  function places(nodes, {width = 900, height = 700} = {}) {
    const under = new Map([...nodes.keys()].map(id => [id, []]));
    for (const node of nodes.values()) if (under.has(node.parent)) under.get(node.parent).push(node.id);
    const tops = [...nodes.values()].filter(node => !under.has(node.parent)).map(node => node.id);
    const family = (id, across) => {
      const kids = under.get(id), leaves = kids.filter(kid => !under.get(kid).length), blocks = kids.filter(kid => under.get(kid).length).map(kid => family(kid, across));
      if (leaves.length) {
        // One or two rows, so that no line has to run past two other nodes.
        const spots = rows(leaves.length, Math.max(across, Math.ceil(leaves.length / 2)));
        blocks.splice(Math.floor(blocks.length / 2), 0, new Map(leaves.map((leaf, i) => [leaf, {x: spots[i].x, y: spots[i].row * CELL_H, bend: 0}])));
      }
      const whole = beside(blocks), first = [...whole.values()].filter(at => at.y === 0).map(at => at.x);
      const middle = first.length ? (Math.min(...first) + Math.max(...first)) / 2 : 0, down = CELL_H + LEVEL + (nodes.get(id).big ? BIG : 0);
      return new Map([[id, {x: 0, y: 0, bend: 0}], ...[...whole].map(([key, at]) => [key, {x: at.x - middle, y: at.y + down, bend: at.bend + down}])]);
    };
    let best = null;
    for (let across = 2; across <= 6; across++) for (let wide = 2; wide <= 24; wide++) {
      const lines = [], limit = wide * CELL_W;
      for (const block of tops.filter(id => under.get(id).length).map(id => family(id, across)).sort((a, b) => b.size - a.size)) {
        const line = lines.find(one => { const [from, to] = span(beside([...one, block])); return to - from <= limit; });
        if (line) line.push(block); else lines.push([block]);
      }
      const drawn = lines.map(beside), alone = tops.filter(id => !under.get(id).length);
      if (alone.length) { const spots = rows(alone.length, wide + 1); drawn.push(new Map(alone.map((id, i) => [id, {x: spots[i].x, y: spots[i].row * CELL_H, bend: 0}]))); }
      const out = new Map();
      let y = 0, widest = 0;
      for (const line of drawn) {
        const [from, to] = span(line);
        widest = Math.max(widest, to - from);
        for (const [id, at] of line) out.set(id, {x: Math.round(at.x - (from + to) / 2), y: at.y + y, bend: at.bend + y});
        y = Math.max(...[...out.values()].map(at => at.y)) + CELL_H + LEVEL / 2;
      }
      const across_zoom = (width - 2 * MARGIN) / (widest + CELL_W), zoom = Math.min(MOST, across_zoom, (height - 2 * MARGIN) / y);
      // Readable as a whole: the largest. Otherwise as wide as can be read, and then as low as possible.
      const score = zoom >= READ ? [2, zoom, -y] : [1, Math.round(Math.min(READ, across_zoom) * 50), -y];
      if (!best || score[0] > best.score[0] || (score[0] === best.score[0] && (score[1] > best.score[1] || (score[1] === best.score[1] && score[2] > best.score[2])))) best = {score, out};
    }
    return best ? best.out : new Map();
  }

  // After the owner moved something, nothing that stands somewhere moves: only a node without a place gets one, under its
  // parent and clear of the others. `held` is {id: [x, y]}.
  function settle(nodes, held) {
    const out = new Map();
    for (const id of nodes.keys()) if (held[id]) out.set(id, {x: held[id][0], y: held[id][1], bend: null});
    const free = (x, y) => [...out.values()].every(at => Math.abs(at.x - x) >= CELL_W - 1 || Math.abs(at.y - y) >= CELL_H - 1);
    for (const node of nodes.values()) {
      if (out.has(node.id)) continue;
      const parent = out.get(node.parent), low = Math.max(0, ...[...out.values()].map(at => at.y));
      const x = parent ? parent.x : 0, y = parent ? parent.y + CELL_H + LEVEL : out.size ? low + CELL_H + LEVEL : 0;
      let spot = null;
      // Nearest first: half a cell to either side, or a row further down.
      for (let far = 0; !spot; far++) for (let row = 0; row * 2 <= far && !spot; row++) for (const side of far > row * 2 ? [far - row * 2, row * 2 - far] : [0]) {
        if (free(x + side * HALF, y + row * CELL_H)) { spot = [x + side * HALF, y + row * CELL_H]; break; }
      }
      out.set(node.id, {x: spot[0], y: spot[1], bend: null});
    }
    return out;
  }

  // ---------------------------------------------------------------- drawing it
  const ICONS = {
    global: '<circle cx="200" cy="150" r="116"/><path d="M200 34C136 90 136 210 200 266C264 210 264 90 200 34M88 118H312M88 182H312"/>',
    project: '<path d="M36 60A20 20 0 0 1 56 40H150L184 76H344A20 20 0 0 1 364 96V244A20 20 0 0 1 344 264H56A20 20 0 0 1 36 244ZM36 118H364"/>',
    story: '<path d="M196 66C156 36 96 32 36 44V252C96 240 156 246 196 274ZM204 66C244 36 304 32 364 44V252C304 240 244 246 204 274Z"/>',
    person: '<circle cx="200" cy="98" r="60"/><path d="M80 270C80 212 130 186 200 186S320 212 320 270Z"/>',
    company: '<path d="M92 270V54A16 16 0 0 1 108 38H292A16 16 0 0 1 308 54V270ZM172 270V216H228V270M146 88H168M232 88H254M146 130H168M232 130H254M146 172H168M232 172H254"/>',
    product: '<path d="M200 32L322 92V212L200 272L78 212V92ZM78 92L200 152L322 92M200 152V272"/>',
    note: '<path d="M104 34H246L300 88V272H104ZM246 34V88H300M138 140H266M138 182H266M138 224H214"/>',
    agent: '<path d="M226 32L114 174H190L174 276L286 136H210Z"/>',
    topic: '<path d="M64 60A16 16 0 0 1 80 44H196L338 162A16 16 0 0 1 339 186L258 266A16 16 0 0 1 234 266L64 128Z"/><circle cx="118" cy="94" r="15"/>',
  };
  const icon = kind => `<svg class="agx-icon" viewBox="0 10 400 290" aria-hidden="true">${ICONS[kind] || ICONS.topic}</svg>`;
  const MIN = .2, MAX = 2, SVG = 'http://www.w3.org/2000/svg';
  const clamp = (value, low, high) => Math.min(high, Math.max(low, value));

  // Hangs `list` below a node's box, or above it where there is more room; never over the edge. Without a box it stands at the top.
  function hang(list, box) {
    const stage = list.parentElement, w = stage.clientWidth, h = stage.clientHeight;
    const wide = Math.min(360, w - 16), under = box ? box.bottom + 8 : 8, low = h - 8 - under, high = box ? box.top - 16 : 0;
    list.style.width = wide + 'px'; list.style.maxHeight = 'none';
    const tall = list.scrollHeight, down = low >= Math.min(200, tall) || low >= high, most = Math.max(140, Math.min(440, down ? low : high));
    list.style.maxHeight = most + 'px';
    list.style.left = Math.max(8, Math.min(w - wide - 8, (box ? box.x : w / 2) - wide / 2)) + 'px';
    list.style.top = Math.max(8, Math.min(h - 60, down ? under : box.top - 8 - Math.min(tall, most))) + 'px';
  }

  // The board in `host`. on: {pick(id), moved(id), camera(cam, byOwner), empty()}. The page's own scrolling never moves it.
  function board(host, on) {
    host.innerHTML = '<div class="agx-world"><svg class="agx-lines" aria-hidden="true"></svg></div>';
    const world = host.firstElementChild, lines = world.firstElementChild;
    const cam = {x: 0, y: 0, z: 1}, views = new Map(), touches = new Map();
    let nodes = new Map(), at = new Map(), drag = null, dragged = false, picked = null;

    function paintCamera(tell = true) {
      world.style.transform = `translate(${cam.x}px, ${cam.y}px) scale(${cam.z})`;
      // Words keep their size on screen while the chart gets smaller, up to a point.
      world.style.setProperty('--words', String(clamp(.94 / cam.z, 1, 1.5)));
      host.classList.toggle('agx-far', cam.z < .42);
      on.camera({...cam}, tell);
    }
    function look(x, y, z, tell) {
      const was = world.style.getPropertyValue('--words');
      cam.x = x; cam.y = y; cam.z = clamp(z, MIN, MAX);
      paintCamera(tell);
      // Another size of the words makes every node taller or shorter, and the lines start under the words.
      if (world.style.getPropertyValue('--words') !== was) measure(); else if (cam.z !== drawn) drawLines();
    }
    function zoomAt(x, y, factor) {
      const z = clamp(cam.z * factor, MIN, MAX), k = z / cam.z;
      look(x - (x - cam.x) * k, y - (y - cam.y) * k, z);
    }
    const zoomBy = factor => zoomAt(host.clientWidth / 2, host.clientHeight / 2, factor);

    function bounds() {
      const all = [...at.values()];
      return {left: Math.min(...all.map(p => p.x)) - HALF, right: Math.max(...all.map(p => p.x)) + HALF, top: Math.min(...all.map(p => p.y)) - UP, bottom: Math.max(...[...at].map(([id, p]) => p.y - UP + (views.get(id)?.tall || CELL_H)))};
    }
    // The whole chart when it can be read like that; otherwise its top at a readable size. `whole` always shows all of it.
    function fit(whole = false, read = READ) {
      if (!at.size || !host.clientWidth) return;
      const b = bounds(), w = host.clientWidth, h = host.clientHeight, wide = (w - 2 * MARGIN) / (b.right - b.left), all = Math.min(MOST, wide, (h - 2 * MARGIN) / (b.bottom - b.top));
      const z = clamp(whole ? all : Math.max(all, read), MIN, MAX), fits = (b.right - b.left) * z <= w - MARGIN;
      const first = at.values().next().value, middle = fits ? (b.left + b.right) / 2 : [...nodes.values()].filter(node => node.big).map(node => at.get(node.id).x)[0] ?? first.x;
      const tall = (b.bottom - b.top) * z;
      look(w / 2 - middle * z, tall <= h - 2 * MARGIN ? Math.min((h - tall) / 2, 64) - b.top * z : MARGIN - b.top * z, z, whole);
    }
    function reveal(id, centre = false) {
      const p = at.get(id);
      if (!p) return;
      const x = p.x * cam.z + cam.x, y = p.y * cam.z + cam.y, w = host.clientWidth, h = host.clientHeight, side = Math.min(80, w / 4);
      if (centre) { const z = Math.max(cam.z, READ); look(w / 2 - p.x * z, h * .28 - p.y * z, z); return; }
      const dx = clamp(x, side, w - side) - x, dy = clamp(y, 40, Math.max(40, h - 120)) - y;
      if (dx || dy) look(cam.x + dx, cam.y + dy, cam.z);
    }

    let drawn = 0;      // the zoom the lines were drawn for: moving the board alone leaves them as they are
    function drawLines() {
      drawn = cam.z;
      const starts = new Map(), out = [];
      for (const node of nodes.values()) {
        const a = at.get(node.parent), b = at.get(node.id);
        if (!a || !b) continue;
        if (!starts.has(node.parent)) starts.set(node.parent, []);
        starts.get(node.parent).push({node, a, b});
      }
      for (const [parent, list] of starts) {
        // Lines leave a node side by side, in the order in which they spread.
        list.sort((p, q) => Math.atan2(p.b.x - p.a.x, Math.abs(p.b.y - p.a.y) + 60) - Math.atan2(q.b.x - q.a.x, Math.abs(q.b.y - q.a.y) + 60));
        const step = list.length > 1 ? Math.min(9, 54 / (list.length - 1)) : 0;
        list.forEach(({node, a, b}, i) => {
          const x0 = a.x + (i - (list.length - 1) / 2) * step, y0 = a.y - UP + (views.get(parent)?.tall || CELL_H) + 4, y1 = b.y - UP - 7, head = Math.min(6, 4 / cam.z);
          const turn = b.bend === null || b.bend === undefined ? y1 : Math.min(y1, b.bend - UP - 7), reach = Math.max(18, Math.abs(turn - y0) * .55);
          const path = `M${x0} ${y0}C${x0} ${y0 + reach} ${b.x} ${turn - reach} ${b.x} ${turn}${turn < y1 ? `V${y1}` : ''}`;
          out.push(`<g class="agx-line${node.kind === 'story' ? ' agx-to-story' : ''}${node.quiet || node.away ? ' agx-line-quiet' : ''}"><path d="${path}"/><path class="agx-head" d="M${b.x - head} ${y1 - head}H${b.x + head}L${b.x} ${y1 + head * .8}Z"/></g>`);
        });
      }
      lines.innerHTML = out.join('');
    }

    function put(id) { const p = at.get(id), v = views.get(id); v.el.style.transform = `translate(${p.x}px, ${p.y - UP}px) translateX(-50%)`; }
    // What the chart holds now, and where. Nodes that stay keep their element, so the focus and an open list survive a re-read.
    function show(next, where) {
      nodes = next; at = new Map(where);
      for (const [id, v] of views) if (!nodes.has(id)) { v.el.remove(); views.delete(id); }
      let before = lines;
      for (const node of nodes.values()) {
        let v = views.get(node.id);
        if (!v) {
          const el = document.createElement('button');
          el.type = 'button'; el.dataset.node = node.id; el.setAttribute('aria-haspopup', 'dialog');
          v = {el, sign: '', tall: 0};
          views.set(node.id, v);
        }
        const flag = node.asks ? node.asks === 1 ? 'Needs you' : `${node.asks} need you` : '';
        const sign = JSON.stringify([node.kind, node.title, node.sub, flag, node.big, node.quiet || node.away]);
        if (v.sign !== sign) {
          v.sign = sign;
          v.el.className = `agx-node agx-${node.kind}${node.big ? ' agx-big' : ''}${node.quiet || node.away ? ' agx-quiet' : ''}`;
          v.el.innerHTML = `${icon(node.kind)}<span class="agx-title"></span><span class="agx-sub"></span>${flag ? `<span class="agx-flag">${flag}</span>` : ''}`;
          v.el.querySelector('.agx-title').textContent = node.title; v.el.querySelector('.agx-sub').textContent = node.sub;
          v.el.title = node.title;
        }
        v.el.setAttribute('aria-expanded', String(picked === node.id));
        if (before.nextSibling !== v.el) before.after(v.el);
        before = v.el;
        put(node.id);
      }
      measure();
    }
    // Lines start under the words, so the height of every node is read once after a change.
    function measure() {
      if (!host.clientWidth) return;
      for (const v of views.values()) v.tall = v.el.offsetHeight;
      drawLines();
    }
    function pick(id) {
      if (picked) views.get(picked)?.el.setAttribute('aria-expanded', 'false');
      picked = id;
      if (id) views.get(id)?.el.setAttribute('aria-expanded', 'true');
    }
    // A node's box on the board's own screen, for the list that hangs from it.
    function boxOf(id) {
      const p = at.get(id), v = views.get(id);
      return p && v ? {x: p.x * cam.z + cam.x, top: (p.y - UP) * cam.z + cam.y, bottom: (p.y - UP + v.tall) * cam.z + cam.y} : null;
    }

    // ---- hands. A drag on a node moves it, a drag beside one moves the board, two fingers zoom.
    // The page may be zoomed as a whole (the text size setting), so what the pointer reports is brought back to the board's own pixels.
    const point = event => { const box = host.getBoundingClientRect(), k = box.width / host.clientWidth || 1; return [(event.clientX - box.left) / k, (event.clientY - box.top) / k]; };
    const outside = event => !!event.target.closest?.('[data-chart-ignore]');
    function pinch() {
      const [a, b] = [...touches.values()];
      drag = {pinch: true, span: Math.hypot(a[0] - b[0], a[1] - b[1]) || 1, x: (a[0] + b[0]) / 2, y: (a[1] + b[1]) / 2, cam: {...cam}};
      dragged = true;
    }
    function down(event) {
      if (event.button > 0 || outside(event)) return;
      const [x, y] = point(event), node = event.target.closest?.('[data-node]')?.dataset.node;
      dragged = false;
      if (event.pointerType === 'touch') { touches.set(event.pointerId, [x, y]); if (touches.size === 2) { pinch(); return; } if (touches.size > 2) return; }
      drag = {by: event.pointerId, x, y, node, from: node ? {...at.get(node)} : {...cam}, slack: event.pointerType === 'touch' ? 8 : 4};
    }
    function move(event) {
      if (touches.has(event.pointerId)) touches.set(event.pointerId, point(event));
      if (!drag) return;
      if (drag.pinch) {
        if (touches.size < 2) return;
        const [a, b] = [...touches.values()], x = (a[0] + b[0]) / 2, y = (a[1] + b[1]) / 2, z = clamp(drag.cam.z * Math.hypot(a[0] - b[0], a[1] - b[1]) / drag.span, MIN, MAX), k = z / drag.cam.z;
        look(x - (drag.x - drag.cam.x) * k, y - (drag.y - drag.cam.y) * k, z);
        return;
      }
      if (drag.by !== event.pointerId) return;
      const [x, y] = point(event), dx = x - drag.x, dy = y - drag.y;
      if (!dragged) {
        if (Math.hypot(dx, dy) < drag.slack) return;
        dragged = true;
        try { host.setPointerCapture(event.pointerId); } catch (_) { /* The pointer is gone already. */ }
        host.classList.add('agx-dragging');
      }
      if (!drag.node) { look(drag.from.x + dx, drag.from.y + dy, cam.z); return; }
      if (!at.has(drag.node)) return;
      at.set(drag.node, {x: Math.round(drag.from.x + dx / cam.z), y: Math.round(drag.from.y + dy / cam.z), bend: null});
      put(drag.node); drawLines();
    }
    function up(event) {
      touches.delete(event.pointerId);
      if (!drag || (drag.by !== undefined && drag.by !== event.pointerId)) return;
      const was = drag;
      drag = null;
      host.classList.remove('agx-dragging');
      if (was.pinch) { if (touches.size === 1) { const [[id, [x, y]]] = [...touches]; drag = {by: id, x, y, from: {...cam}, slack: 0}; } return; }
      if (was.node && dragged && at.has(was.node)) on.moved(was.node);
      if (!was.node && !dragged && event.type === 'pointerup') on.empty();
    }
    function click(event) {
      const node = event.target.closest?.('[data-node]');
      if (!node || outside(event)) return;
      if (dragged && event.detail) { dragged = false; return; }      // the end of a drag, not a click
      on.pick(node.dataset.node);
    }
    function wheel(event) {
      if (outside(event)) return;
      event.preventDefault();
      const unit = event.deltaMode === 1 ? 32 : event.deltaMode === 2 ? host.clientHeight : 1, dx = event.deltaX * unit, dy = event.deltaY * unit;
      if (event.ctrlKey || event.metaKey) { zoomAt(...point(event), Math.exp(-clamp(dy, -240, 240) * (Math.abs(dy) >= 50 ? .0018 : .01))); return; }
      const aside = event.shiftKey && !dx;
      look(cam.x - (aside ? dy : dx), cam.y - (aside ? 0 : dy), cam.z);
    }
    function focused(event) {
      host.scrollTop = host.scrollLeft = 0;      // a browser scrolls a focused node into view by itself; the board does that here
      const id = event.target.closest?.('[data-node]')?.dataset.node;
      if (id && event.target.matches(':focus-visible')) reveal(id);
    }
    host.addEventListener('pointerdown', down); host.addEventListener('pointermove', move);
    host.addEventListener('pointerup', up); host.addEventListener('pointercancel', up);
    host.addEventListener('click', click); host.addEventListener('wheel', wheel, {passive: false}); host.addEventListener('focusin', focused);

    return {show, fit, look, zoomBy, reveal, measure, pick, boxOf, hang: (list, id) => hang(list, boxOf(id)), places: () => at, camera: () => ({...cam})};
  }

  return {model, places, settle, board, hang, icon, asks, later, closed};
})();
if (typeof module !== 'undefined') module.exports = explorerChart;
