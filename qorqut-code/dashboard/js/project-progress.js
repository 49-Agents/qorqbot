async function renderProjectProgress(container, days = 30) {
  const {project} = state, page = container._projectPage = {};
  const active = () => container.isConnected && container._projectPage === page && state.project === project && state.tab === 'progress' && state.scope !== 'global';
  const periods = [30, 90, 365].map(n => `<button type="button" data-days="${n}" aria-pressed="${n === days}">${n} days</button>`);
  container.innerHTML = `<section class="project-progress-page"><header><h1>Progress</h1><div class="seg" role="group" aria-label="Chart period">${periods.join('')}</div></header><div class="project-progress-results"><p role="status">Loading progress…</p></div></section>`;
  for (const button of container.querySelectorAll('[data-days]')) button.onclick = () => renderProjectProgress(container, +button.dataset.days);
  const find = selector => container.querySelector(selector);
  try {
    const data = coreData(await post(`/project/${encodeURIComponent(project)}/operations/project_progress_get`, {days}));
    if (!active()) return;
    sjConfigure(data);
    const {series, totals, undated} = data;
    // A 520 x 120 plot from x=30 with its baseline at y=128.
    const chart = key => {
      const top = Math.max(1, ...series.map(day => day[key])), step = 520 / Math.max(1, series.length);
      const bars = series.map((day, i) => {
        const height = day[key] / top * 116;
        return `<rect x="${30 + i * step}" y="${128 - height}" width="${Math.max(1, step - 2)}" height="${height}" rx="1"><title>${esc(day.date)}: ${day[key]}</title></rect>`;
      });
      return `<svg class="project-progress-chart" viewBox="0 0 560 150" role="img" aria-label="Daily counts, maximum ${top}"><text x="0" y="12">${top}</text><text x="0" y="127">0</text><path d="M30 8V128H558" fill="none" stroke="var(--line)"/>${bars.join('')}</svg>`;
    };
    const metric = ([key, label]) => {
      const note = undated[key] ? `<p class="muted">${undated[key]} without a recorded date, included in the total.</p>` : '';
      return `<article class="project-progress-metric"><h2>${label}</h2><strong>${Number(totals[key]).toLocaleString()}</strong><span class="muted"> recorded total</span>${chart(key)}<div class="project-progress-axis"><span>${esc(series[0].date)}</span><span>${esc(series.at(-1).date)}</span></div>${note}</article>`;
    };
    const metrics = [['tasks_done', 'Tasks done'], ['actions', 'Actions'], ['signoffs_approved', 'Signoffs approved']].map(metric);
    find('.project-progress-results').innerHTML = `<div class="project-progress-grid">${metrics.join('')}</div><p class="project-progress-coverage">Daily counts · ${esc(SJ_LABEL)}. ${esc(data.coverage)}</p>`;
  } catch (error) {
    if (!active()) return;
    find('[role=status]').textContent = error.message || 'Progress unavailable.';
    const retry = Object.assign(document.createElement('button'), {type: 'button', className: 'btn-line btn-sm', textContent: 'Try again'});
    retry.onclick = () => renderProjectProgress(container, days);
    find('.project-progress-results').append(retry);
  }
}
