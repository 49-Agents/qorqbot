let globalFilingCostsGeneration = 0;

// Backend decimals stay text (no float round trip); anything but plain decimal text is never shown as free.
function filingCostMoney(value) {
  if (typeof value !== 'string' || !/^\d+(?:\.\d+)?$/.test(value)) return 'Unavailable';
  const [whole, fraction = ''] = value.split('.');
  return `$${whole.replace(/\B(?=(\d{3})+(?!\d))/g, ',')}.${fraction.padEnd(2, '0')}`;
}

async function filingCostsMount(c) {
  const generation = ++globalFilingCostsGeneration;
  const current = () => generation === globalFilingCostsGeneration && c.isConnected && costsPageActive();
  const calls = new Map();
  let cursor = null, selection = 0, sequence = 0, loading = false, loaded = false, range = {};
  c.innerHTML = `<header class="costs-subhead filing-costs-heading"><div><h2>Context usage</h2></div>
    <label>Period<select id="filing-cost-period" class="inp"><option value="month">This month</option><option value="all">All time</option></select></label>
    </header>
    <div class="filing-cost-total" id="filing-cost-total" aria-live="polite"><span class="muted">Loading…</span></div>
    <div id="filing-cost-status" role="status" class="muted"></div>
    <div id="filing-cost-table"></div>
    <div class="filing-cost-more"><button type="button" class="ghost" id="filing-cost-more" hidden>Load more</button></div>`;
  const [period, status, body, total, more] = ['period', 'status', 'table', 'total', 'more'].map(id => $(`#filing-cost-${id}`, c));

  const monthRange = () => {
    const now = new Date(), year = now.getUTCFullYear(), month = now.getUTCMonth();
    const day = (m, d) => new Date(Date.UTC(year, m, d)).toISOString().slice(0, 10);
    return {start_date: day(month, 1), end_date: day(month + 1, 0)};
  };
  const when = value => {
    const date = new Date(value || NaN);
    if (Number.isNaN(date.getTime())) return value || 'Unavailable';
    return sjDateTime(date, {month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23'}) + ' ' + SJ_ZONE;
  };
  const row = call => {
    const cost = call.usage.cost_usd;
    // An unfinished call, or usage not proven final, has recorded only part of what it may cost.
    const partial = cost !== null && (call.state !== 'completed' || call.evidence?.limitations?.length > 0);
    return `<div class="filing-cost-call" role="rowgroup" data-filing-call="${esc(call.call_id)}">
      <div class="filing-cost-row" role="row">
        <span role="cell" data-label="Date"><strong>${esc(when(call.started_at))}</strong></span>
        <span role="cell" data-label="Model" class="filing-cost-model">${esc(call.observed.model || call.observed.provider || 'Unavailable')}</span>
        <span role="cell" data-label="Recorded cost" class="filing-cost-amount${cost === null ? ' is-unknown' : ''}">${esc(filingCostMoney(cost))}${partial ? '<small>Partial</small>' : ''}</span>
      </div></div>`;
  };
  const paint = (aggregates, coverage) => {
    const gaps = (source, keys) => keys.some(key => source?.[key] !== 0);
    const incomplete = gaps(aggregates, ['unknown_cost_calls', 'unfinished_calls', 'events_not_ready'])
      || gaps(coverage, ['partial_events', 'unavailable_events', 'unscanned_events', 'ready_events_without_calls']);
    total.innerHTML = `<div class="filing-cost-subtotal"><span class="filing-cost-label">Recorded cost</span>
      <strong>${esc(filingCostMoney(aggregates.known_cost_usd))}</strong><small class="filing-cost-period">${period.value === 'all' ? 'All time' : 'This month'}</small></div>
      ${incomplete ? '<p class="filing-cost-caveat">Some costs unavailable</p>' : ''}`;
    body.innerHTML = !calls.size ? '<p class="empty">No recorded costs for this period</p>'
      : `<div class="filing-cost-table" role="table" aria-label="Context usage">
      <div class="filing-cost-row filing-cost-head" role="row"><span role="columnheader">Date</span><span role="columnheader">Model</span><span role="columnheader">Cost</span></div>
      ${[...calls.values()].map(row).join('')}</div>`;
  };

  // The dates are frozen per selection (`fresh`): the backend binds a cursor to its exact filters.
  const load = async (reset = false, fresh = reset) => {
    if (!current() || (loading && !reset)) return;
    if (fresh) range = period.value === 'all' ? {} : monthRange();
    const mine = ++sequence, mySelection = reset ? ++selection : selection;
    const stale = () => !current() || mySelection !== selection || mine !== sequence;
    loading = true;
    status.textContent = '';
    if (reset) {
      cursor = null;
      loaded = false;
      calls.clear();
      more.hidden = true;
      total.innerHTML = '<span class="muted">Loading…</span>';
      body.innerHTML = '<p class="muted" role="status">Loading…</p>';
    }
    more.disabled = true;
    try {
      const result = coreData(await post('/root/operations/context_filing_costs', {...range, limit: 10, ...(cursor ? {cursor} : {})}));
      if (stale()) return;
      const {format, calls: page, aggregates, coverage} = result || {};
      if (!(format === 'qorqut-context-usage-v1' && Array.isArray(page) && aggregates && typeof aggregates === 'object'
          && coverage && typeof coverage === 'object'
          && page.every(call => typeof call?.call_id === 'string' && call.usage && call.observed && call.configured))) {
        throw new Error('The Context usage response is not in the expected format');
      }
      for (const call of page) calls.set(call.call_id, call);
      cursor = result.next_cursor || null;
      loaded = true;
      paint(aggregates, coverage);
      more.hidden = !cursor;
    } catch (error) {
      if (stale()) return;
      status.innerHTML = `<span role="alert">Couldn't load. Retry</span> <button type="button" class="ghost" id="filing-cost-retry">Retry</button>`;
      $('#filing-cost-retry', c).onclick = () => load(!loaded, false);
      if (!loaded) {
        total.innerHTML = '<span class="muted">Unavailable</span>';
        body.innerHTML = '';
      }
      more.hidden = !cursor;
    } finally {
      if (mine === sequence) {
        loading = false;
        if (current()) more.disabled = false;
      }
    }
  };
  period.onchange = () => load(true);
  more.onclick = () => load(false);
  await load(true);
}
