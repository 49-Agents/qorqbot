let globalCostsGeneration = 0;

function costsMoney(value) {
  // Number(null) is 0: a missing amount must not read as free.
  if (value == null || value === '') return 'Unavailable';
  const number = Number(value), size = Math.abs(number);
  if (!Number.isFinite(number)) return '—';
  return (number < 0 ? '−$' : '$') + size.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: size > 0 && size < 1 ? 4 : 2});
}

const costsPageActive = () => state.scope === 'global' && state.globalTab === 'costs';

async function renderGlobalCosts(c) {
  const generation = ++globalCostsGeneration;
  const current = () => generation === globalCostsGeneration && c.isConnected && costsPageActive();
  // Cells are [html, class]; the html must already be escaped.
  const line = (cells, kind = '') => `<div class="costs-row ${kind}" role="row">${cells.map(([html, cls = '']) => `<span role="cell" class="${cls}">${html}</span>`).join('')}</div>`;
  const table = (label, kind, heads, lines) => `<div class="costs-table ${kind}" role="table" aria-label="${esc(label)}"><div class="costs-row costs-head" role="row">${
    heads.map(head => `<span role="columnheader">${esc(head)}</span>`).join('')}</div>${lines.join('')}</div>`;
  const numeric = text => [text, 'costs-num'];

  function paintSummary(host, data) {
    const {total} = data, known = total.known_subtotal === true;
    const jumps = {filing: 'costs-filing', background_ai: 'costs-background'};
    const bases = {estimate: 'Estimated', provider: 'Provider-reported', recorded: 'Recorded', mixed: 'Mixed basis', none: 'No data',
      observed: 'Observed charges (known subtotal)', unavailable: 'Unavailable'};
    const sum = value => numeric(known ? filingCostMoney(value) : costsMoney(value));
    const lines = data.sources.map(source => {
      const target = jumps[source.key], label = esc(source.label);
      // Context usage amounts are backend decimal text, shown by its own formatter.
      const amount = value => numeric(source.key !== 'filing' ? costsMoney(value) : value == null ? 'Unavailable' : filingCostMoney(value));
      return line([[target ? `<button type="button" class="costs-jump" data-costs-jump="${esc(target)}">${label}</button>` : label],
        amount(source.month_usd), amount(source.total_usd), [esc(bases[source.basis] || source.basis || ''), 'costs-basis']]);
    });
    lines.push(line([[known ? 'Total spend (known subtotal)' : 'Total spend'], sum(total.month_usd), sum(total.total_usd), ['']], 'costs-total'));
    host.innerHTML = table('Costs by source', 'costs-summary', ['Source', 'This month', 'All time', 'Basis'], lines)
      + (total.incomplete_sources?.length || data.context_usage_error
        ? `<p class="costs-note costs-incomplete" role="${data.context_usage_error ? 'alert' : 'note'}">Some costs unavailable</p>` : '');
    host.querySelectorAll('[data-costs-jump]').forEach(button => button.onclick = () =>
      document.getElementById(button.dataset.costsJump)?.scrollIntoView({behavior: 'smooth', block: 'start'}));
  }

  function paintBackground(host, rows) {
    const programs = {'learnings.extract': 'Learning extraction', 'context.file': 'Context filing (legacy)', 'context.summarize': 'Context summaries',
      'context.map': 'Context maps', 'agent.compact': 'Agent compaction'};
    host.innerHTML = '<header class="costs-subhead"><div><h2>Background AI</h2><p>Estimated model usage by background programs.</p></div></header>'
      + (rows.length ? table('Background AI costs', 'costs-programs', ['Program', 'Calls', 'This month', 'All time'], rows.map(row => line([
        [esc(programs[row.program] || row.program)], numeric(Number(row.calls || 0).toLocaleString()),
        numeric(costsMoney(row.month_usd)), numeric(costsMoney(row.total_usd))]))) : '<p class="empty">No background AI costs recorded.</p>');
  }

  async function load() {
    try {
      const data = coreData(await post('/root/operations/costs_overview', {}));
      if (!current()) return;
      if (!Array.isArray(data?.sources) || !data.total) throw new Error('Costs are unavailable');
      paintSummary($('#costs-summary', c), data);
      paintBackground($('#costs-background', c), data.background_ai || []);
    } catch {
      if (!current()) return;
      $('#costs-summary', c).innerHTML = '<p role="alert">Couldn\'t load the costs.</p><button type="button" class="btn-line btn-sm" id="costs-retry">Try again</button>';
      $('#costs-retry', c).onclick = load;
    }
  }

  c.innerHTML = `<section class="pane global-content global-costs" aria-label="Costs">
<div class="global-eyebrow">Global</div>
<header class="global-heading"><h1>Costs</h1></header>
<div id="costs-summary"><p class="muted" role="status">Loading costs…</p></div>
<div class="costs-subtables"><section class="costs-sub" id="costs-filing"></section><section class="costs-sub" id="costs-background"></section></div></section>`;
  filingCostsMount($('#costs-filing', c));
  await load();
}
