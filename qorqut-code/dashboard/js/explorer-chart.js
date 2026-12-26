// Nodes (global, project, story) with their task rows; js/context-brain.js stands its own nodes on the same board.
const explorerChart = (() => {
  const closed = task => task.status === 'done' || task.status === 'cancelled';
  const later = (task, now = Date.now()) => !!task.snoozed_until && Date.parse(task.snoozed_until) > now;
  const asks = (task, now) => !later(task, now) && !!(task.user_needed || task.input_needed);
  const STAGES = {working: 0, in_progress: 0, open: 1, needs_input: 1};
  const stage = task => STAGES[task.work_status || task.status] ?? 2;
  const compare = (a, b, now) => (asks(b, now) - asks(a, now)) || String(a.due || '9').localeCompare(String(b.due || '9'))
    || stage(a) - stage(b) || String(a.title || '').localeCompare(String(b.title || ''));

  // A task's own tasks follow it, then those put off ('Later'), then a story's finished children ('Done').
  function rowsOf(tasks, story, now) {
    const ids = new Set(tasks.map(task => task.id)), below = new Map();
    for (const task of tasks) {
      const parent = ids.has(task.parent_id) ? task.parent_id : null; if (!below.has(parent)) below.set(parent, []);
      below.get(parent).push(task);
    }
    const rows = [];
    // `under` only where the parent is the row above, not when the parent alone is put off.
    const add = (parent, above) => {
      const list = below.get(parent) || []; below.delete(parent);
      for (const task of list.sort((a, b) => compare(a, b, now))) {
        const fold = later(task, now) ? 'Later' : ''; rows.push({task, under: above === fold, fold, asks: asks(task, now)});
        add(task.id, fold);
      }
    };
    add(null, null); if (story && asks(story, now)) rows.unshift({task: story, under: false, fold: '', asks: true, own: true});
    for (const task of story?.children || []) if (closed(task)) rows.push({task, under: false, fold: 'Done', asks: false});
    return ['', 'Later', 'Done'].flatMap(fold => rows.filter(row => row.fold === fold));
  }

  // projects: [{id, slug, name, parent: id|null}] in order; tasks: Map(scope -> unfinished tasks), '' is Global.
  // Returns Map(id -> node) in tree order; `all` false leaves out what has nothing open.
  function model(projects, tasks, {all = true, now = Date.now()} = {}) {
    const nodes = new Map(), children = new Map(), slugs = new Map(projects.map(project => [project.id, project.slug]));
    const put = (node, parent) => { nodes.set(node.id, {...node, parent, tasks: []}); children.set(node.id, []); };
    put({id: 'global', kind: 'global', scope: '', title: 'Global'}, null);
    for (const project of projects) {
      const {slug, name, parent} = project;
      put({id: 'p:' + slug, kind: 'project', scope: slug, title: name || slug, project},
        slugs.has(parent) && parent !== project.id ? 'p:' + slugs.get(parent) : null);
    }
    for (const [scope, list] of tasks) {
      const home = scope ? 'p:' + scope : 'global'; if (!nodes.has(home)) continue;
      const byId = new Map(list.map(task => [task.id, task]));
      const homeOf = task => {
        const seen = new Set([task.id]);
        for (let at = byId.get(task.parent_id); at && !seen.has(at.id); at = byId.get(at.parent_id)) {
          if (at.task_type === 'story') return at.id ? `t:${scope}:${at.id}` : home; seen.add(at.id);
        }
        return home;
      };
      for (const task of list) if (task.task_type === 'story')
        put({id: task.id ? `t:${scope}:${task.id}` : home, kind: 'story', scope, title: task.title || 'Untitled story', task}, homeOf(task));
      for (const task of list) if (task.task_type !== 'story') nodes.get(homeOf(task)).tasks.push(task);
    }
    for (const node of nodes.values()) {
      const seen = new Set([node.id]); let at = node.parent; for (; at && !seen.has(at); at = nodes.get(at).parent) seen.add(at);
      if (at === node.id) node.parent = null; // a parent that would close a circle is not followed
      if (node.parent) children.get(node.parent).push(node.id);
    }
    for (const node of nodes.values()) {
      const {task} = node, active = node.tasks.filter(item => !later(item, now)); node.rows = rowsOf(node.tasks, task, now);
      node.open = active.length; node.asks = active.filter(item => asks(item, now)).length + (task && asks(task, now) ? 1 : 0);
      const putOff = node.tasks.length - active.length, done = node.rows.filter(row => row.fold === 'Done').length;
      const said = [node.open ? `${node.open} open` : putOff ? `${putOff} for later` : '',
        done ? `${done}${task.children_has_more ? '+' : ''} done` : ''].filter(Boolean);
      node.away = !!task && later(task, now) && !node.open;
      node.sub = node.away ? 'Later' : said.join(', ') || (task ? 'No tasks' : 'Nothing open');
      node.busy = node.kind === 'story' ? !node.away : node.open > 0;
    }
    const shown = new Map();
    const visit = id => {
      const node = nodes.get(id), at = shown.size; shown.set(id, node);
      let alive = node.busy;
      const rank = kid => 2 * (nodes.get(kid).kind === 'story') + nodes.get(kid).away;
      for (const child of children.get(id).sort((a, b) => rank(a) - rank(b))) alive = visit(child) || alive;
      node.quiet = !alive; if (!all && !alive) for (const key of [...shown.keys()].slice(at)) shown.delete(key);
      return alive;
    };
    for (const node of [...nodes.values()].filter(item => !item.parent)) visit(node.id);
    const parents = new Set([...shown.values()].map(node => node.parent));
    for (const node of shown.values()) node.big = !node.parent && parents.has(node.id);
    return shown;
  }

  const CELL_W = 152, CELL_H = 154, LEVEL = 48, BIG = 18, MARGIN = 26, READ = .66, MOST = 1.1;
  const UP = 24, HALF = CELL_W / 2;

  // Leaves in rows of at most `across`; every second row is offset half a cell so a line passes between two above.
  function grid(ids, across) {
    const count = ids.length, lines = Math.ceil(count / across), spots = []; const first = Math.ceil(count / lines);
    for (let row = 0; row < lines; row++) {
      const size = Math.floor(count / lines) + (row < count % lines ? 1 : 0);
      for (let i = 0; i < size; i++)
        spots.push({x: (i - (size - 1) / 2 + ((first - size + row) % 2) / 2) * CELL_W, y: row * CELL_H, bend: 0});
    }
    return new Map(ids.map((id, i) => [id, spots[i]]));
  }
  function beside(blocks) {
    const out = new Map();
    for (const block of blocks) {
      let shift = -Infinity;
      for (const a of out.values()) for (const b of block.values()) if (Math.abs(a.y - b.y) < CELL_H) shift = Math.max(shift, a.x + CELL_W - b.x);
      if (shift === -Infinity) shift = 0;
      for (const [id, at] of block) out.set(id, {...at, x: at.x + shift});
    }
    return out;
  }
  const extent = values => [Math.min(...values), Math.max(...values)];
  const span = block => extent([...block.values()].map(at => at.x));

  // Map(id -> {x, y, bend}) for a view of width by height px; `bend` is the top of the level a node hangs from.
  function places(nodes, {width = 900, height = 700} = {}) {
    const children = new Map([...nodes.keys()].map(id => [id, []])), tops = [];
    for (const node of nodes.values()) {
      if (children.has(node.parent)) children.get(node.parent).push(node.id);
      else tops.push(node.id);
    }
    const hasKids = id => children.get(id).length > 0;
    const family = (id, across) => {
      const kids = children.get(id), leaves = kids.filter(kid => !hasKids(kid));
      const blocks = kids.filter(hasKids).map(kid => family(kid, across));
      // one or two rows, so no line runs past two other nodes
      if (leaves.length) blocks.splice(Math.floor(blocks.length / 2), 0, grid(leaves, Math.max(across, Math.ceil(leaves.length / 2))));
      const whole = beside(blocks), first = [...whole.values()].filter(at => at.y === 0).map(at => at.x);
      const [from, to] = first.length ? extent(first) : [0, 0];
      const middle = (from + to) / 2, down = CELL_H + LEVEL + (nodes.get(id).big ? BIG : 0);
      return new Map([[id, {x: 0, y: 0, bend: 0}], ...[...whole].map(([key, at]) =>
        [key, {x: at.x - middle, y: at.y + down, bend: at.bend + down}])]);
    };
    const alone = tops.filter(id => !hasKids(id)); let best;
    for (let across = 2; across <= 6; across++) {
      const families = tops.filter(hasKids).map(id => family(id, across)).sort((a, b) => b.size - a.size);
      for (let wide = 2; wide <= 24; wide++) {
        const lines = [];
        for (const block of families) {
          const line = lines.find(one => { const [from, to] = span(beside([...one, block])); return to - from <= wide * CELL_W; });
          if (line) line.push(block);
          else lines.push([block]);
        }
        const drawn = lines.map(beside), out = new Map(); if (alone.length) drawn.push(grid(alone, wide + 1));
        let y = 0, widest = 0;
        for (const line of drawn) {
          const [from, to] = span(line); widest = Math.max(widest, to - from);
          for (const [id, at] of line) out.set(id, {x: Math.round(at.x - (from + to) / 2), y: at.y + y, bend: at.bend + y});
          y = Math.max(...[...out.values()].map(at => at.y)) + CELL_H + LEVEL / 2;
        }
        const fitted = (width - 2 * MARGIN) / (widest + CELL_W), zoom = Math.min(MOST, fitted, (height - 2 * MARGIN) / y);
        // Readable whole: the largest. Otherwise as wide as can be read, then as low as possible.
        const score = zoom >= READ ? [2, zoom, -y] : [1, Math.round(Math.min(READ, fitted) * 50), -y];
        const differs = best ? score.findIndex((value, i) => value !== best.score[i]) : 0;
        if (!best || (differs >= 0 && score[differs] > best.score[differs])) best = {score, out};
      }
    }
    return best.out;
  }

  // After a manual move, placed nodes stay; only a node without a place gets one. `held` is {id: [x, y]}.
  function settle(nodes, held) {
    const out = new Map(); for (const id of nodes.keys()) if (held[id]) out.set(id, {x: held[id][0], y: held[id][1], bend: null});
    const free = (x, y) => [...out.values()].every(at => Math.abs(at.x - x) >= CELL_W - 1 || Math.abs(at.y - y) >= CELL_H - 1);
    const nearest = (x, y) => {
      for (let far = 0; ; far++) for (let row = 0; row * 2 <= far; row++) {
        const side = (far - row * 2) * HALF, down = y + row * CELL_H;
        for (const across of side ? [x + side, x - side] : [x]) if (free(across, down)) return {x: across, y: down, bend: null};
      }
    };
    for (const node of nodes.values()) {
      if (out.has(node.id)) continue;
      const parent = out.get(node.parent), low = Math.max(0, ...[...out.values()].map(at => at.y));
      out.set(node.id, nearest(parent ? parent.x : 0, parent ? parent.y + CELL_H + LEVEL : out.size ? low + CELL_H + LEVEL : 0));
    }
    return out;
  }

  const paths = (...all) => all.map(d => `<path d="${d}"/>`).join('');
  const ICONS = {
    global: '<circle cx="200" cy="150" r="116"/>' + paths('M200 34C136 90 136 210 200 266C264 210 264 90 200 34M88 118H312M88 182H312'),
    project: paths('M36 60A20 20 0 0 1 56 40H150L184 76H344A20 20 0 0 1 364 96V244A20 20 0 0 1 344 264H56A20 20 0 0 1 36 244ZM36 118H364'),
    story: paths('M196 66C156 36 96 32 36 44V252C96 240 156 246 196 274ZM204 66C244 36 304 32 364 44V252C304 240 244 246 204 274Z'),
    person: '<circle cx="200" cy="98" r="60"/>' + paths('M80 270C80 212 130 186 200 186S320 212 320 270Z'),
    company: paths('M92 270V54A16 16 0 0 1 108 38H292A16 16 0 0 1 308 54V270ZM172 270V216H228V270M146 88H168M232 88H254M146 130H168M232 130H254M146 172H168M232 172H254'),
    product: paths('M200 32L322 92V212L200 272L78 212V92ZM78 92L200 152L322 92M200 152V272'),
    note: paths('M104 34H246L300 88V272H104ZM246 34V88H300M138 140H266M138 182H266M138 224H214'),
    agent: paths('M226 32L114 174H190L174 276L286 136H210Z'),
    topic: paths('M64 60A16 16 0 0 1 80 44H196L338 162A16 16 0 0 1 339 186L258 266A16 16 0 0 1 234 266L64 128Z')
      + '<circle cx="118" cy="94" r="15"/>',
  };
  const icon = kind => `<svg class="agx-icon" viewBox="0 10 400 290" aria-hidden="true">${ICONS[kind] || ICONS.topic}</svg>`;
  const clamp = (value, low, high) => Math.min(high, Math.max(low, value)); const zoomed = z => clamp(z, .2, 2);

  // Hangs `list` below a node's box, or above where there is more room, inside the edges; no box puts it at the top.
  function hang(list, box) {
    const {clientWidth: w, clientHeight: h} = list.parentElement;
    const wide = Math.min(360, w - 16), under = box ? box.bottom + 8 : 8, low = h - 8 - under, high = box ? box.top - 16 : 0;
    list.style.width = wide + 'px'; list.style.maxHeight = 'none';
    const tall = list.scrollHeight, down = low >= Math.min(200, tall) || low >= high;
    const most = Math.max(140, Math.min(440, down ? low : high)); list.style.maxHeight = most + 'px';
    list.style.left = Math.max(8, Math.min(w - wide - 8, (box ? box.x : w / 2) - wide / 2)) + 'px';
    list.style.top = Math.max(8, Math.min(h - 60, down ? under : box.top - 8 - Math.min(tall, most))) + 'px';
  }

  // on: {pick(id), moved(id), camera(cam, byOwner), empty()}. Screen px = chart * cam.z + cam.x|y.
  function board(host, on) {
    host.innerHTML = '<div class="agx-world"><svg class="agx-lines" aria-hidden="true"></svg></div>';
    const world = host.firstElementChild, lines = world.firstElementChild;
    const cam = {x: 0, y: 0, z: 1}, views = new Map(), touches = new Map();
    let nodes = new Map(), at = new Map(), drag = null, dragged = false, picked = null;
    let drawn = 0; // zoom the lines were drawn for; panning leaves them as they are

    const words = () => world.style.getPropertyValue('--words');
    function look(x, y, z, tell = true) {
      const before = words(); cam.x = x; cam.y = y; cam.z = zoomed(z);
      world.style.transform = `translate(${cam.x}px, ${cam.y}px) scale(${cam.z})`;
      world.style.setProperty('--words', String(clamp(.94 / cam.z, 1, 1.5)));
      host.classList.toggle('agx-far', cam.z < .42); on.camera({...cam}, tell);
      // another word size changes node heights, and the lines start under the words
      if (words() !== before) measure();
      else if (cam.z !== drawn) drawLines();
    }
    // Scales about screen point (x, y), starting from camera `from`, which looked at screen point (px, py).
    function zoomAt(x, y, z, from = cam, px = x, py = y) {
      z = zoomed(z); const k = z / from.z; look(x - (px - from.x) * k, y - (py - from.y) * k, z);
    }
    const zoomBy = factor => zoomAt(host.clientWidth / 2, host.clientHeight / 2, cam.z * factor);
    const tallOf = id => views.get(id)?.tall || CELL_H;

    // The whole chart when readable, else its top at a readable size; `whole` always shows all.
    function fit(whole = false, read = READ) {
      const w = host.clientWidth, h = host.clientHeight; if (!at.size || !w) return;
      const [left, right] = extent([...at.values()].map(p => p.x)); const top = Math.min(...[...at.values()].map(p => p.y)) - UP;
      const bottom = Math.max(...[...at].map(([id, p]) => p.y - UP + tallOf(id))); const across = right - left + 2 * HALF;
      const all = Math.min(MOST, (w - 2 * MARGIN) / across, (h - 2 * MARGIN) / (bottom - top));
      const z = zoomed(whole ? all : Math.max(all, read)); const big = [...nodes.values()].find(node => node.big);
      const middle = across * z <= w - MARGIN ? (left + right) / 2 : (big ? at.get(big.id) : at.values().next().value).x;
      const tall = (bottom - top) * z;
      look(w / 2 - middle * z, tall <= h - 2 * MARGIN ? Math.min((h - tall) / 2, 64) - top * z : MARGIN - top * z, z, whole);
    }
    function reveal(id, centre = false) {
      const p = at.get(id); if (!p) return;
      const w = host.clientWidth, h = host.clientHeight, side = Math.min(80, w / 4);
      if (centre) { const z = Math.max(cam.z, READ); return look(w / 2 - p.x * z, h * .28 - p.y * z, z); }
      const x = p.x * cam.z + cam.x, y = p.y * cam.z + cam.y;
      const dx = clamp(x, side, w - side) - x, dy = clamp(y, 40, Math.max(40, h - 120)) - y;
      if (dx || dy) look(cam.x + dx, cam.y + dy, cam.z);
    }

    function drawLines() {
      drawn = cam.z; const families = new Map(), out = [];
      for (const node of nodes.values()) {
        const a = at.get(node.parent), b = at.get(node.id); if (!a || !b) continue;
        if (!families.has(node.parent)) families.set(node.parent, []);
        families.get(node.parent).push({node, a, b});
      }
      const angle = ({a, b}) => Math.atan2(b.x - a.x, Math.abs(b.y - a.y) + 60);
      for (const [parent, list] of families) {
        list.sort((p, q) => angle(p) - angle(q)); const gap = list.length > 1 ? Math.min(9, 54 / (list.length - 1)) : 0;
        list.forEach(({node, a, b}, i) => {
          const x0 = a.x + (i - (list.length - 1) / 2) * gap, y0 = a.y - UP + tallOf(parent) + 4;
          const y1 = b.y - UP - 7, head = Math.min(6, 4 / cam.z);
          const turn = b.bend == null ? y1 : Math.min(y1, b.bend - UP - 7), reach = Math.max(18, Math.abs(turn - y0) * .55);
          const curve = `M${x0} ${y0}C${x0} ${y0 + reach} ${b.x} ${turn - reach} ${b.x} ${turn}${turn < y1 ? `V${y1}` : ''}`;
          const style = (node.kind === 'story' ? ' agx-to-story' : '') + (node.quiet || node.away ? ' agx-line-quiet' : '');
          out.push(`<g class="agx-line${style}"><path d="${curve}"/><path class="agx-head" d="M${b.x - head} ${y1 - head}H${b.x + head}L${b.x} ${y1 + head * .8}Z"/></g>`);
        });
      }
      lines.innerHTML = out.join('');
    }
    function position(id) {
      const p = at.get(id); views.get(id).el.style.transform = `translate(${p.x}px, ${p.y - UP}px) translateX(-50%)`;
    }
    // Nodes that stay keep their element, so focus and an open list survive a re-read.
    function show(next, where) {
      nodes = next; at = new Map(where);
      for (const [id, view] of views) if (!nodes.has(id)) { view.el.remove(); views.delete(id); }
      let previous = lines;
      for (const node of nodes.values()) {
        let view = views.get(node.id);
        if (!view) {
          const el = document.createElement('button'); el.type = 'button';
          el.dataset.node = node.id; el.setAttribute('aria-haspopup', 'dialog');
          view = {el, sign: '', tall: 0}; views.set(node.id, view);
        }
        const {el} = view, quiet = node.quiet || node.away;
        const flag = !node.asks ? '' : node.asks === 1 ? 'Needs you' : `${node.asks} need you`;
        const sign = JSON.stringify([node.kind, node.title, node.sub, flag, node.big, quiet]);
        if (view.sign !== sign) {
          view.sign = sign; el.className = `agx-node agx-${node.kind}${node.big ? ' agx-big' : ''}${quiet ? ' agx-quiet' : ''}`;
          el.innerHTML = `${icon(node.kind)}<span class="agx-title"></span><span class="agx-sub"></span>${flag ? `<span class="agx-flag">${flag}</span>` : ''}`;
          el.querySelector('.agx-title').textContent = node.title; el.querySelector('.agx-sub').textContent = node.sub;
          el.title = node.title;
        }
        el.setAttribute('aria-expanded', String(picked === node.id)); if (previous.nextSibling !== el) previous.after(el);
        previous = el; position(node.id);
      }
      measure();
    }
    function measure() {
      if (!host.clientWidth) return;
      for (const view of views.values()) view.tall = view.el.offsetHeight;
      drawLines();
    }
    function pick(id) {
      if (picked) views.get(picked)?.el.setAttribute('aria-expanded', 'false');
      picked = id;
      if (id) views.get(id)?.el.setAttribute('aria-expanded', 'true');
    }
    function boxOf(id) {
      const p = at.get(id), view = views.get(id); if (!p || !view) return null;
      const top = (p.y - UP) * cam.z + cam.y; return {x: p.x * cam.z + cam.x, top, bottom: (p.y - UP + view.tall) * cam.z + cam.y};
    }

    // Pointer position in the board's own px: the page may be zoomed as a whole.
    const point = event => {
      const box = host.getBoundingClientRect(), k = box.width / host.clientWidth || 1;
      return [(event.clientX - box.left) / k, (event.clientY - box.top) / k];
    };
    const ignored = event => !!event.target.closest?.('[data-chart-ignore]');
    const nodeOf = event => event.target.closest?.('[data-node]')?.dataset.node;
    const pinched = () => {
      const [a, b] = [...touches.values()];
      return {span: Math.hypot(a[0] - b[0], a[1] - b[1]), x: (a[0] + b[0]) / 2, y: (a[1] + b[1]) / 2};
    };
    function down(event) {
      if (event.button > 0 || ignored(event)) return;
      const [x, y] = point(event), node = nodeOf(event), touch = event.pointerType === 'touch'; dragged = false;
      if (touch) {
        touches.set(event.pointerId, [x, y]);
        if (touches.size === 2) {
          const start = pinched(); drag = {...start, pinch: true, span: start.span || 1, cam: {...cam}}; dragged = true;
        }
        if (touches.size > 1) return;
      }
      drag = {by: event.pointerId, x, y, node, from: node ? {...at.get(node)} : {...cam}, slack: touch ? 8 : 4};
    }
    function move(event) {
      if (touches.has(event.pointerId)) touches.set(event.pointerId, point(event));
      if (!drag) return;
      if (drag.pinch) {
        if (touches.size < 2) return;
        const now = pinched();
        return zoomAt(now.x, now.y, drag.cam.z * now.span / drag.span, drag.cam, drag.x, drag.y);
      }
      if (drag.by !== event.pointerId) return;
      const [x, y] = point(event), dx = x - drag.x, dy = y - drag.y;
      if (!dragged) {
        if (Math.hypot(dx, dy) < drag.slack) return;
        dragged = true;
        try { host.setPointerCapture(event.pointerId); } catch { /* pointer already gone */ }
        host.classList.add('agx-dragging');
      }
      const {node, from} = drag; if (!node) return look(from.x + dx, from.y + dy, cam.z);
      if (!at.has(node)) return;
      at.set(node, {x: Math.round(from.x + dx / cam.z), y: Math.round(from.y + dy / cam.z), bend: null});
      position(node); drawLines();
    }
    function up(event) {
      touches.delete(event.pointerId); if (!drag || (drag.by !== undefined && drag.by !== event.pointerId)) return;
      const {pinch, node} = drag; drag = null; host.classList.remove('agx-dragging');
      if (pinch) {
        if (touches.size !== 1) return;
        const [[by, [x, y]]] = [...touches]; drag = {by, x, y, from: {...cam}, slack: 0};
      } else if (node) {
        if (dragged && at.has(node)) on.moved(node);
      } else if (!dragged && event.type === 'pointerup') on.empty();
    }
    function click(event) {
      const node = nodeOf(event); if (!node || ignored(event)) return;
      if (dragged && event.detail) dragged = false; // the end of a drag, not a click
      else on.pick(node);
    }
    function wheel(event) {
      if (ignored(event)) return;
      event.preventDefault();
      const unit = event.deltaMode === 1 ? 32 : event.deltaMode === 2 ? host.clientHeight : 1;
      const dx = event.deltaX * unit, dy = event.deltaY * unit;
      if (event.ctrlKey || event.metaKey)
        return zoomAt(...point(event), cam.z * Math.exp(-clamp(dy, -240, 240) * (Math.abs(dy) >= 50 ? .0018 : .01)));
      const aside = event.shiftKey && !dx; look(cam.x - (aside ? dy : dx), cam.y - (aside ? 0 : dy), cam.z);
    }
    function focused(event) {
      host.scrollTop = host.scrollLeft = 0; // undo the browser's own scroll to a focused node
      const id = nodeOf(event); if (id && event.target.matches(':focus-visible')) reveal(id);
    }
    const listeners = {pointerdown: down, pointermove: move, pointerup: up, pointercancel: up, click, focusin: focused};
    for (const [type, listener] of Object.entries(listeners)) host.addEventListener(type, listener);
    host.addEventListener('wheel', wheel, {passive: false});

    return {show, fit, look, zoomBy, reveal, measure, pick, boxOf, hang: (list, id) => hang(list, boxOf(id)),
      places: () => at, camera: () => ({...cam})};
  }

  return {model, places, settle, board, hang, icon, asks, later, closed};
})();
if (typeof module !== 'undefined') module.exports = explorerChart;
