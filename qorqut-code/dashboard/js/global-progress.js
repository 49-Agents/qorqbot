const globalProgressCache = new Map();

function globalProgressMount(host) {
  const signal = pageReads.signal;
  const metrics = [['tasks_done', 'Tasks done', 'gp-tasks'], ['inbox_messages', 'Inbox messages', 'gp-inbox'], ['learnings_accepted', 'Accepted learnings', 'gp-learnings']];
  let days = 30, series;
  host.innerHTML = `<section class="global-progress" aria-label="Project activity"><header><div class="seg" role="group" aria-label="Chart period">${
    [30, 120, 365].map(n => `<button type="button" data-days="${n}" aria-pressed="${n === days}">${n} days</button>`).join('')}</div><div class="global-progress-legend">${
    metrics.map(([, label, cls]) => `<span class="${cls}">${label}</span>`).join('')}</div></header><div class="global-progress-plot" role="status">Loading activity…</div></section>`;
  const plot = host.querySelector('.global-progress-plot'), buttons = host.querySelectorAll('[data-days]');
  const current = () => host.isConnected && !signal.aborted;

  function draw() {
    if (!current() || !series) return;
    const rows = series.slice(-days), end = rows.length - 1;
    const width = Math.max(280, plot.clientWidth), height = width < 550 ? 260 : Math.min(420, Math.max(300, width * .3));
    // Plot margins: left 36, right 18, top 20, bottom 34.
    const x = i => 36 + i * (width - 54) / end;
    // Each series has its own scale of four whole steps; only Tasks done gets a visible axis.
    const scales = metrics.map(([key, , cls]) => {
      const step = Math.ceil(Math.max(4, ...rows.map(row => row[key])) / 4);
      return {key, cls, step, y: value => height - 34 - value * (height - 54) / (step * 4)};
    });
    const grid = [0, 1, 2, 3, 4].map(i => {
      const value = i * scales[0].step, at = scales[0].y(value);
      return `<line class="gp-grid" x1="36" x2="${width - 18}" y1="${at}" y2="${at}"/><text class="gp-axis-label" x="24" y="${at + 4}" text-anchor="end">${value}</text>`;
    }).join('');
    const lines = scales.map(({key, cls, step, y}) => {
      const todayY = y(rows[end][key]);
      return `<g class="${cls}" data-scale-ceiling="${step * 4}"><polyline class="gp-line" points="${rows.slice(0, -1).map((row, i) => `${x(i)},${y(row[key])}`).join(' ')
        }"/><line class="gp-line gp-today" x1="${x(end - 1)}" y1="${y(rows[end - 1][key])}" x2="${x(end)}" y2="${todayY}"/><circle cx="${x(end)}" cy="${todayY}" r="3" fill="currentColor"/></g>`;
    }).join('');
    const dates = [['start', 0], ['middle', Math.floor(end / 2)], ['end', end]].map(([anchor, i]) =>
      `<text x="${x(i)}" y="${height - 8}" text-anchor="${anchor}">${esc(sjDayLabel(rows[i].date))}${i === end ? ' · today' : ''}</text>`).join('');
    plot.removeAttribute('role');
    plot.innerHTML = `<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="Daily tasks, inbox messages, and accepted learnings across workspaces, last ${days} days, ${esc(SJ_LABEL)
      }. Each series uses its own scale; the visible axis is Tasks done. Today is incomplete." tabindex="0">${grid
      }<text class="gp-axis-title" x="${-(height - 54) / 2 - 20}" y="14" text-anchor="middle" transform="rotate(-90)">Tasks done</text>${lines}${dates
      }<line class="gp-cursor" y1="20" y2="${height - 34}" hidden/></svg><output class="gp-readout" hidden></output>`;
    const svg = plot.querySelector('svg'), cursor = plot.querySelector('.gp-cursor'), readout = plot.querySelector('output');
    let selected = end;
    function inspect(i) {
      selected = Math.max(0, Math.min(end, i));
      const row = rows[selected], at = x(selected);
      cursor.setAttribute('x1', at); cursor.setAttribute('x2', at); cursor.removeAttribute('hidden');
      readout.hidden = false;
      readout.textContent = `${sjDayLabel(row.date)}${selected === end ? ' · today' : ''} · ${metrics.map(([key, label]) => `${row[key]} ${label.toLowerCase()}`).join(' · ')}`;
    }
    svg.onpointermove = event => {
      const point = svg.createSVGPoint();
      point.x = event.clientX; point.y = event.clientY;
      inspect(Math.round((point.matrixTransform(svg.getScreenCTM().inverse()).x - 36) / (width - 54) * end));
    };
    svg.onpointerleave = svg.onblur = () => {
      cursor.setAttribute('hidden', ''); readout.hidden = true;
    };
    svg.onfocus = () => inspect(selected);
    svg.onkeydown = event => {
      const move = {ArrowLeft: -1, ArrowRight: 1}[event.key];
      if (!move) return;
      event.preventDefault();
      inspect(selected + move);
    };
  }

  async function load() {
    plot.textContent = 'Loading activity…';
    const day = sjToday();
    try {
      let entry = globalProgressCache.get('global');
      if (!entry || entry.signal?.aborted || entry.day !== day || Date.now() - entry.at > 60000) {
        entry = {day, at: Date.now(), signal, promise: pageReadPost('/root/operations/global_progress_get', {days: 365}, signal).then(coreData)};
        globalProgressCache.set('global', entry);
        // A settled snapshot drops its signal, so it outlives the page that fetched it.
        entry.promise.then(() => { entry.signal = null; }, () => {
          if (globalProgressCache.get('global') === entry) globalProgressCache.delete('global');
        });
      }
      const data = await entry.promise;
      sjConfigure(data);
      if (!Array.isArray(data.series) || data.series.length !== 365 || data.series.some(row => metrics.some(([key]) => !Number.isInteger(row[key]))))
        throw new Error('Activity history unavailable');
      series = data.series;
      draw();
    } catch {
      if (!current()) return;
      plot.textContent = 'Activity unavailable. ';
      plot.appendChild(Object.assign(document.createElement('button'), {type: 'button', className: 'btn-line btn-sm', textContent: 'Try again', onclick: load}));
    }
  }

  buttons.forEach(button => button.onclick = () => {
    days = Number(button.dataset.days);
    buttons.forEach(other => other.setAttribute('aria-pressed', String(other === button)));
    draw();
  });
  let seenWidth = plot.clientWidth;
  const observer = new ResizeObserver(() => {
    if (!current()) observer.disconnect();
    else if (plot.clientWidth !== seenWidth) { seenWidth = plot.clientWidth; draw(); }
  });
  observer.observe(plot);
  load();
}
