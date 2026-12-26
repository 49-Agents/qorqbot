// Tests slice this source by the indented declaration lines and the comment above CHECKS, and run the slices alone.
T_VIEW_LABEL.changes = 'Changes';
T_VIEW_ICON.changes = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><path d="M4 6h16M4 12h16M4 18h16"/></svg>';

function overseerMount(p) {
  const host = p.el.querySelector('#agpad-body');
  if (!host) return;
  const root = document.createElement('section');
  root.className = 'overseer';
  host.append(root);
  let disposed = false, generation = 0, signoff = null, thread = null, selected = null;
  const read = async path => coreData(await api('/overseer' + path));
  const e = value => esc(value == null ? '' : String(value));
  const json = value => e(JSON.stringify(value, null, 2));
  const pageNote = page => `<p class="overseer-notice">${e(page?.availability || 'unavailable')}${page?.complete === false ? ' · Incomplete' : ''}</p>${(page?.gaps || []).map(g => `<p class="overseer-notice">${e(g.code)} ${e(g.detail || '')}</p>`).join('')}`;
  const discussion = page => `${pageNote(page)}${(page?.items || []).map(x => `<p><strong>${e(x.actor?.label || 'Unknown')}</strong> · ${e(x.kind)} · ${e(x.at)}\n${e(x.availability === 'available' ? x.text : 'Unavailable')}</p>`).join('')}`;
  const addDiscussion = (area, x) => area.insertAdjacentHTML('beforeend', discussion({availability: 'available', items: [x]}));
  const stopSignoff = () => {
    signoff?.dispose();
    signoff = null;
    thread?.dispose?.();
    thread = null;
  };
  const TABS = [['proposals', 'Delta proposals'], ['clusters', 'Observations'], ['flares', 'Flares'], ['runs', 'Runs'], ['batches', 'Review batches'], ['deltas', 'Deltas'], ['queue', 'Accepted queue'], ['applications', 'Application history']];
  const openTab = tab => {
    const view = {proposals, clusters, flares, runs}[tab];
    if (view) view();
    else list(tab);
  };
  function run(tab, title, loader, paint) {
    const stamp = ++generation, current = () => !disposed && stamp === generation;
    stopSignoff();
    root.innerHTML = `<nav class="seg overseer-tabs" aria-label="Changes">${TABS.map(([id, label]) => `<button type="button" data-tab="${id}" aria-pressed="${tab === id}">${label}</button>`).join('')}</nav><div class="overseer-content"><h2>${e(title)}</h2><p>Loading…</p></div>`;
    root.querySelectorAll('[data-tab]').forEach(b => b.onclick = () => openTab(b.dataset.tab));
    const box = root.querySelector('.overseer-content');
    Promise.resolve().then(loader).then(data => { if (current()) paint(box, data); })
      .catch(error => { if (current()) box.innerHTML = `<h2>${e(title)}</h2><p role="alert">${e(error.message || 'Unavailable')}</p>`; });
  }
  const button = (label, action) => Object.assign(document.createElement('button'), {type: 'button', className: 'overseer-item', textContent: label, onclick: action});
  function loadMore(load) {
    const b = document.createElement('button'), problem = document.createElement('span'), row = document.createElement('div');
    b.type = 'button';
    b.className = 'btn-line btn-sm';
    b.textContent = 'Load more';
    problem.setAttribute('role', 'alert');
    b.onclick = async () => {
      b.disabled = true;
      problem.textContent = '';
      try { await load(); }
      catch (err) {
        b.disabled = false;
        problem.textContent = err.message;
      }
    };
    row.className = 'overseer-more';
    row.dataset.more = 'true';
    row.append(b, problem);
    return row;
  }
  function paged(box, path, draw, first) {
    const area = document.createElement('div');
    box.append(area);
    const append = data => {
      area.insertAdjacentHTML('beforeend', pageNote(data));
      (data.items || []).forEach(item => draw(area, item));
      area.querySelector('[data-more]')?.remove();
      if (data.next_cursor) area.append(loadMore(async () => append(await read(path + (path.includes('?') ? '&' : '?') + 'cursor=' + encodeURIComponent(data.next_cursor)))));
    };
    if (first) append(first);
    else read(path).then(append).catch(err => { area.textContent = err.message; });
  }
  function list(kind) {
    selected = {kind};
    const path = kind === 'queue' ? '/applications?queue=unimplemented' : '/' + kind;
    const title = TABS.find(([id]) => id === kind)?.[1];
    run(kind, title, () => read(path), (box, page) => {
      box.innerHTML = `<h2>${e(title)}</h2>`;
      if (kind !== 'batches') {
        const search = Object.assign(document.createElement('input'), {type: 'search', placeholder: 'Filter loaded items'});
        search.setAttribute('aria-label', 'Filter loaded items');
        search.oninput = () => box.querySelectorAll('.overseer-item').forEach(b => { b.hidden = !b.textContent.toLowerCase().includes(search.value.toLowerCase()); });
        box.append(search);
      }
      if (!page.items?.length) box.insertAdjacentHTML('beforeend', '<p>No items available.</p>');
      paged(box, path, (area, item) => {
        if (kind === 'batches') area.append(button(`${item.created_at} · ${item.item_count} changes`, () => batch(item.id)));
        else if (kind === 'deltas') area.append(button(`${item.summary} · ${item.decision} · revision ${item.revision}`, () => delta(item.id)));
        else area.append(button(`${item.summary} · ${item.phase} · checks ${item.checks?.state || 'unknown'}`, () => application(item.id)));
      }, page);
    });
  }
  function batch(id) {
    selected = {kind: 'batch', id};
    run('batches', 'Review batch', () => read('/batches/' + encodeURIComponent(id)), (box, data) => {
      box.innerHTML = `<h2>Review batch</h2><p>${e(data.batch.created_at)}</p><div class="overseer-list"></div><h3>Discussion</h3>`;
      const items = box.querySelector('.overseer-list');
      for (const item of data.items || []) {
        const head = item.detail ? `${item.detail.summary} · revision ${item.revision} · current decision ${item.detail.decision}` : `Unavailable change · revision ${item.revision}`;
        const b = button(`${head}\n${item.ranking_reason}`, () => delta(item.delta_id, item.revision));
        b.disabled = !item.detail || item.availability !== 'available';
        items.append(b);
      }
      paged(box, `/batches/${encodeURIComponent(id)}/discussion`, addDiscussion, data.discussion);
    });
  }
  function signoffView(box, options) {
    const node = document.createElement('div');
    box.append(node);
    signoff = sgCreateView({active: () => !disposed && node.isConnected, body: () => node, inline: true, ...options});
    signoff.paint();
  }
  function signoffMount(box, ref, readonly) {
    if (!ref?.signoff_id) return;
    const scoped = ref.review_scope?.kind === 'project', projectId = scoped ? ref.review_scope.project_id : null;
    const project = scoped ? (state.projects || []).find(b => (b.id || b.project_id) === projectId) : null;
    if (scoped && !project?.slug) return box.insertAdjacentHTML('beforeend', '<p>Signoff workspace unavailable.</p>');
    signoffView(box, {global: !project, workspace: () => project?.slug || 'scope:global',
      item: () => ({id: ref.signoff_id, projectId: project ? projectId : null}), expectedBinding: ref, readOnly: readonly});
  }
  function delta(id, revision) {
    selected = {kind: 'delta', id, revision};
    const base = '/deltas/' + encodeURIComponent(id), path = base + (revision ? '?revision=' + encodeURIComponent(revision) : '');
    run('deltas', 'Change', () => read(path), (box, d) => {
      const v = d.delta, s = d.support || {}, at = name => box.querySelector(`[data-${name}]`);
      box.innerHTML = `<h2>${e(v.summary)}</h2><p>Displayed revision ${e(d.revision)}${d.historical ? ' · Historical' : ''} · Current revision ${e(d.current_revision)}</p><p>Current decision: ${e(d.decision)} · Accepted revision: ${e(d.accepted_revision ?? 'none')}</p><p>${e(v.change_direction)}</p><p>Scope: ${e(v.scope?.description)}</p><details><summary>Scope and targets</summary><pre>${json(v.scope)}\n${json(v.target_refs || [])}</pre></details><p>Ranking: ${e(v.ranking_reason)}</p><p>Support: ${e(s.proposal_count)} proposals · ${e(s.event_count)} events · ${e(s.episode_count)} episodes</p><p>Uncertainties: ${e((v.uncertainties || []).join('; ') || 'None recorded')}</p><div data-current></div><h3>Proposals and evidence</h3><div data-proposals></div><div data-evidence></div><h3>Decision history</h3><div data-decisions></div><h3>Versions</h3><div data-versions></div><h3>Discussion</h3><div data-discussion></div><div data-application></div><h3>Owner input</h3><div data-signoff></div>`;
      if (d.historical) at('current').append(button('Open current change', () => delta(id)));
      for (const x of d.proposals || []) at('proposals').insertAdjacentHTML('beforeend', `<details><summary>${e(x.summary)} · ${e(x.origin_type)}</summary><p>Observed: ${e(x.observed_fact)}</p><p>Interpretation: ${e(x.interpretation)}</p><p>Scope: ${e(x.scope?.description)}</p></details>`);
      for (const item of d.evidence || []) {
        const block = document.createElement('details');
        block.innerHTML = `<summary>${e(item.role)} · ${e(item.ref?.kind)} · ${e(item.availability)}</summary><p>${e(item.availability === 'available' ? item.excerpt || '' : 'Evidence unavailable')}</p><div></div>`;
        at('evidence').append(block);
        if (item.availability !== 'available') continue;
        block.ontoggle = async () => {
          if (!block.open || block.dataset.loaded || block.dataset.loading) return;
          block.dataset.loading = '1';
          const set = (part, text) => { block.querySelector(part).textContent = text; };
          const label = state => set('summary', `${item.role || ''} · ${item.ref?.kind || ''} · ${state}`);
          try {
            const content = await read(`${base}/evidence/${encodeURIComponent(item.proposal_id)}/${encodeURIComponent(item.source_index)}?revision=${encodeURIComponent(d.revision)}`);
            const there = content.availability === 'available';
            set('p', there ? '' : 'Evidence unavailable');
            label(content.availability);
            block.querySelector('div').innerHTML = (there ? `<pre>${json(content.content)}</pre>` : '<p>Evidence unavailable</p>') + pageNote(content);
            if (there) block.dataset.loaded = '1';
          } catch (err) {
            label('unavailable');
            set('p', 'Evidence unavailable');
            set('div', `${err.message || 'Source read failed'}. Close and reopen to retry.`);
          } finally { delete block.dataset.loading; }
        };
      }
      paged(at('decisions'), base + '/decisions', (area, x) => area.insertAdjacentHTML('beforeend', `<p>${e(x.purpose)} · ${e(x.at)} · targets ${json(x.targets)}\nOwner: ${e(x.notes)}\nChoices: ${e((x.selected_choice_ids || []).join(', '))}\nRequest: ${json(x.request_ref)}\nResponse: ${json(x.response_ref)}\nInterpretation: ${json(x.interpretation)}\nResult: ${json(x.result)}</p>`), d.decision_history);
      paged(at('versions'), base + '/revisions', (area, x) => area.append(button(`Revision ${x.revision} · ${x.summary}`, () => delta(id, x.revision))), d.versions);
      paged(at('discussion'), base + '/discussion', addDiscussion, d.discussion);
      if (d.application) at('application').append(button(`Application · ${d.application.phase} · checks ${d.application.checks?.state || 'unknown'}`, () => application(d.application.id)));
      signoffMount(at('signoff'), d.review_input, d.historical || d.review_input?.target_revision !== d.revision || !d.available_actions?.includes('open_signoff'));
    });
  }
  function application(id, planRevision) {
    selected = {kind: 'application', id, planRevision};
    const base = '/applications/' + encodeURIComponent(id), path = base + (planRevision ? '?plan_revision=' + encodeURIComponent(planRevision) : '');
    run('applications', 'Application', () => read(path), (box, d) => {
      const a = d.application, at = name => box.querySelector(`[data-${name}]`);
      box.innerHTML = `<h2>${e(a.summary)}</h2><p>Phase: ${e(a.phase)} · Accepted revision: ${e(a.accepted_revision)}</p><p>Merge: ${a.merge ? e(a.merge.merged_commit) : 'Not merged'} · Checks: ${e(a.checks?.state || 'unknown')} · Refresh: ${e(a.refresh?.state || 'unknown')}</p><pre>${json(a.checks?.receipts || [])}</pre><p>External tasks: ${json(a.external_tasks || [])}</p><p>Displayed plan: ${e(d.displayed_plan_revision ?? 'none')}${d.historical ? ' · Historical' : ''} · Current plan: ${e(d.current_plan_revision ?? 'none')}</p><pre>${json(d.plan)}</pre><div data-current></div><h3>Plan history</h3><div data-plans></div><h3>Events</h3><div data-events></div><h3>Discussion</h3><div data-discussion></div><h3>Owner input</h3><div data-signoff></div>`;
      at('current').append(button('Open change', () => delta(a.delta_id)));
      if (d.historical) at('current').append(button('Open current plan', () => application(id)));
      paged(at('plans'), base + '/plans', (area, x) => area.append(button(`Plan ${x.revision} · ${x.intended_outcome}`, () => application(id, x.revision))), d.plan_history);
      paged(at('events'), base + '/events', (area, x) => area.insertAdjacentHTML('beforeend', `<p>${e(x.at)} · ${e(x.kind)} · ${x.availability === 'available' ? json(x.data) : 'Unavailable'}</p>`), d.events);
      paged(at('discussion'), base + '/discussion', addDiscussion, d.discussion);
      const input = d.waiting_input, shown = d.displayed_plan_revision;
      const differs = (value, other) => value != null && value !== other;
      const stale = input?.purpose === 'plan'
        ? !d.plan || d.plan.revision !== shown || d.current_plan_revision !== shown || a.plan_revision !== shown || input.application_id !== a.id
          || input.application_revision !== a.revision || input.plan_revision !== shown || input.target_revision !== d.plan.delta_revision
        : differs(input?.target_revision, a.accepted_revision);
      signoffMount(at('signoff'), input, d.historical || !d.available_actions?.includes('open_signoff') || stale
        || differs(input?.application_id, a.id) || differs(input?.application_revision, a.revision) || differs(input?.plan_revision, shown));
    });
  }
  const op = async (name, body) => coreData(await post('/root/operations/' + name, {scope: 'global', ...(body || {})}));
  const when = value => value ? String(value).slice(0, 16).replace('T', ' ') + ' UTC' : '';
  const count = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
  const STATES = {waiting_for_approval: 'Waiting for approval', approved: 'Approved', rejected: 'Rejected'};
  const KINDS = {owner_complaint: 'The owner said', agent_failure: 'An agent did', tool_problem: 'A tool failed', tool_pattern: 'Repeated manual work', other: 'Other'};
  const choices = (box, label, options, current, pick) => {
    const bar = document.createElement('nav');
    bar.className = 'seg';
    bar.setAttribute('aria-label', label);
    box.append(bar);
    for (const [id, text] of options) {
      const b = Object.assign(document.createElement('button'), {type: 'button', textContent: text, onclick: () => pick(id)});
      b.setAttribute('aria-pressed', String(current === id));
      bar.append(b);
    }
  };
  function more(box, first, key, next, draw) {
    const area = document.createElement('div');
    area.className = 'overseer-list';
    box.append(area);
    const append = data => {
      (data[key] || []).forEach(item => draw(area, item));
      area.querySelector('[data-more]')?.remove();
      if (data.next_cursor) area.append(loadMore(async () => append(await next(data.next_cursor))));
    };
    append(first);
  }
  const proposalLine = x => `Delta proposal ${x.number}: ${x.title} · ${STATES[x.state] || x.state}`;
  const targetText = x => x.target_kind ? (x.target_name ? `${x.target_kind} · ${x.target_name}` : x.target_kind) : '';
  const targetHtml = x => targetText(x) ? `<span class="overseer-target" data-target-kind="${e(x.target_kind)}">${e(targetText(x))}</span>` : '';
  // The owner's check of a rule an agent filed
  const CHECKS = {unchecked: 'not checked by you', approved: 'approved by you', rejected: 'rejected by you'};
  const checkMark = o => CHECKS[o.owner_check] ? ` · <span class="overseer-check" data-owner-check="${e(o.owner_check)}">${e(CHECKS[o.owner_check])}</span>` : '';
  const observationHtml = o => `<div class="overseer-item"><strong>${e(o.subject)}</strong> · ${e(KINDS[o.kind] || o.kind)} · filed ${e(when(o.filed_at))}${checkMark(o)}\n${e(o.text)}${(o.evidence || []).map(x => `\n<small>${e(x.ref)}${x.quote ? ': “' + e(x.quote) + '”' : ''}</small>`).join('')}${(o.delta_proposals || []).length ? `\n<small>Addressed by ${o.delta_proposals.map(x => 'delta proposal ' + e(x.number) + ' (' + e(STATES[x.state] || x.state) + ')').join(', ')}</small>` : ''}</div>`;
  function proposals(filter) {
    selected = {kind: 'proposals', filter};
    const load = cursor => op('agentic_delta_proposals_list', {...(filter ? {state: filter} : {}), ...(cursor ? {cursor} : {})});
    run('proposals', 'Delta proposals', () => load(), (box, first) => {
      const counts = first.counts || {}, total = Object.values(counts).reduce((a, b) => a + b, 0);
      box.innerHTML = '<h2>Delta proposals</h2><p class="overseer-notice">What the Learning Applier proposes to change in the agentic layer, from the observations of its daily experience extraction. You approve or reject each one in its approval request.</p>';
      choices(box, 'State', [['', `All ${total}`], ...Object.entries(STATES).map(([id, label]) => [id, `${label} ${counts[id] ?? 0}`])], filter || '', id => proposals(id || undefined));
      if (!first.proposals?.length) box.insertAdjacentHTML('beforeend', '<p>No delta proposals here.</p>');
      more(box, first, 'proposals', load, (area, x) => {
        const row = button(`${proposalLine(x)}\naddresses ${count(x.addresses.observations, 'observation')} and ${count(x.addresses.clusters, 'cluster')} · filed ${when(x.created_at)}${x.needs_revision ? ' · the Learning Applier has to revise it and ask again' : ''}`, () => proposal(x.id));
        row.insertAdjacentHTML('afterbegin', targetHtml(x) ? targetHtml(x) + ' ' : '');
        area.append(row);
      });
    });
  }
  function proposal(id) {
    selected = {kind: 'proposal', id};
    run('proposals', 'Delta proposal', () => op('agentic_delta_proposal_get', {proposal_id: id}), (box, data) => {
      const x = data.proposal, request = x.approval_request || {}, at = name => box.querySelector(`[data-${name}]`);
      box.innerHTML = `<h2>Delta proposal ${e(x.number)}: ${e(x.title)}</h2><p><strong>${e(STATES[x.state] || x.state)}</strong>${targetHtml(x) ? ' · ' + targetHtml(x) : ''} · filed ${e(when(x.created_at))}${x.decided_at ? ' · decided ' + e(when(x.decided_at)) : ''}${x.needs_revision ? '\nIts approval request was answered in words without a choice, or was withdrawn. The Learning Applier has to revise the proposal and ask again.' : ''}</p><div data-request></div><h3>Thread</h3><p class="overseer-notice">Talk about this proposal here. Ordubashy answers in the thread, and the Learning Applier reads what was said when it revises the proposal.</p><div data-thread></div><details${request.signoff_id ? '' : ' open'}><summary>Problem and proposed change, as recorded</summary><h3>Problem</h3><p>${e(x.problem)}</p><h3>Proposed change</h3><p>${e(x.change)}</p></details><h3>Addresses</h3><div class="overseer-list" data-addresses></div><h3>What was said</h3><div data-said></div>`;
      if (request.signoff_id) {
        signoffView(at('request'), {global: true, workspace: () => 'scope:global', item: () => ({id: request.signoff_id, projectId: null}),
          onResolved: () => { if (!disposed && selected?.kind === 'proposal' && selected.id === id) proposal(id); }});
        if (typeof conversationMount === 'function') {
          thread = conversationMount(at('thread'), {type: 'signoff', id: request.signoff_id, project: null, project_id: null});
          thread?.expand?.();
        }
      } else at('thread').textContent = 'This proposal has no approval request.';
      const addresses = at('addresses');
      for (const c of x.clusters || []) addresses.append(button(`Cluster: ${c.label}\n${count(c.observations, 'observation')}, ${c.unaddressed} not addressed yet`, () => cluster(c.id)));
      for (const o of x.observations || []) addresses.insertAdjacentHTML('beforeend', observationHtml(o));
      if (!addresses.children.length) addresses.textContent = 'Nothing is linked.';
      const said = at('said');
      const entry = (who, time, body) => `<p>${who} · ${e(when(time))}\n${body}</p>`;
      for (const r of x.owner || []) {
        const lines = [], {decision} = r;
        if (decision) lines.push(entry('<strong>Decision</strong>', decision.at, `${e((decision.choices || []).join(', ') || 'no choice, words only')}${decision.note ? '\n' + e(decision.note) : ''}`));
        for (const note of r.notes || []) if (!decision?.note || note.body !== decision.note) lines.push(entry(`<strong>${e(note.by || 'Note')}</strong>`, note.created_at, e(note.body)));
        for (const m of r.thread || []) lines.push(entry(`<strong>${m.by === 'owner' ? 'You' : 'Ordubashy'}</strong> in the thread`, m.created_at, e(m.body)));
        if (lines.length) said.insertAdjacentHTML('beforeend', lines.join(''));
      }
      if (!said.children.length) said.innerHTML = '<p class="overseer-notice">Nothing yet.</p>';
    });
  }
  function clusters(order) {
    selected = {kind: 'clusters', order};
    const load = cursor => op('experience_clusters_list', {order: order || 'count', ...(cursor ? {cursor} : {})});
    run('clusters', 'Observations', () => load(), (box, first) => {
      box.innerHTML = `<h2>Observations</h2><p class="overseer-notice">Problems the Learning Applier found, filed under the cluster that states the same problem. ${e(count(first.observations_total ?? 0, 'observation'))} in ${e(count(first.clusters_total ?? 0, 'cluster'))}.</p>`;
      choices(box, 'Order', [['count', 'Most filed first'], ['unaddressed', 'Most not addressed first'], ['recent', 'Latest first']], order || 'count', id => clusters(id));
      if (!first.clusters?.length) box.insertAdjacentHTML('beforeend', '<p>No observations have been filed yet.</p>');
      more(box, first, 'clusters', load, (area, c) => {
        const linked = (c.delta_proposals || []).map(x => 'delta proposal ' + x.number + ' (' + (STATES[x.state] || x.state).toLowerCase() + ')').join(', ');
        area.append(button(`${c.rank}. ${c.label}\n${count(c.observations, 'observation')} · ${c.observations_last_30_days} in the last 30 days · ${c.unaddressed} not addressed yet${linked ? ' · ' + linked : ''}`, () => cluster(c.id)));
      });
    });
  }
  function cluster(id) {
    selected = {kind: 'cluster', id};
    run('clusters', 'Cluster', () => op('experience_cluster_get', {cluster_id: id}), (box, first) => {
      const c = first.cluster;
      box.innerHTML = `<h2>${e(c.label)}</h2><p>${e(c.description || '')}</p><p>${e(count(c.observations, 'observation'))} · ${e(c.observations_last_30_days)} in the last 30 days · ${e(c.unaddressed)} not addressed yet · first filed ${e(when(c.first_filed_at))}, last ${e(when(c.last_filed_at))}</p><div class="overseer-list" data-proposals></div><h3>Observations</h3>`;
      for (const x of c.delta_proposals || []) box.querySelector('[data-proposals]').append(button(proposalLine(x), () => proposal(x.id)));
      more(box, first, 'observations', cursor => op('experience_cluster_get', {cluster_id: id, cursor}), (area, o) => area.insertAdjacentHTML('beforeend', observationHtml(o)));
    });
  }
  function flares(filter = 'open') {
    selected = {kind: 'flares', filter};
    const load = cursor => op('flares_list', {state: filter, ...(cursor ? {cursor} : {})});
    run('flares', 'Flares', () => load(), (box, first) => {
      box.innerHTML = `<h2>Flares</h2><p class="overseer-notice">Moments an agent marked as a problem with how agents work. The Learning Applier reviews each open flare in its daily run. ${e(count(first.open_total ?? 0, 'open flare'))}.</p>`;
      choices(box, 'State', [['open', 'Open'], ['closed', 'Closed'], ['all', 'All']], filter, id => flares(id));
      if (!first.flares?.length) box.insertAdjacentHTML('beforeend', `<p>${filter === 'open' ? 'No open flares.' : 'No flares yet.'}</p>`);
      more(box, first, 'flares', load, (area, x) => {
        const outcome = x.state !== 'closed' ? '' : x.observations?.length ? ` · ${count(x.observations.length, 'observation')}` : x.note ? ` · ${x.note.split('\n')[0]}` : '';
        area.append(button(`${when(x.raised_at)} · ${x.agent?.name || x.agent?.id || ''} · ${x.state} · ${count((x.items || []).length, 'item')}${outcome}`, () => flare(x.id)));
      });
    });
  }
  function flare(id) {
    selected = {kind: 'flare', id};
    run('flares', 'Flare', () => op('flare_get', {flare_id: id}), (box, first) => {
      box.innerHTML = `<h2>Flare</h2><p>${e(first.agent?.name || first.agent?.id)} · ${e(when(first.raised_at))} · ${e(first.state)}</p><h3>Tagged items</h3><div data-items></div>${first.state === 'closed' ? `<h3>Note</h3><p>${e(first.note || '')}</p><h3>Observations</h3>${(first.observations || []).map(x => `<p>${e(x)}</p>`).join('')}` : ''}<details><summary>What happened around it</summary><div data-trace></div></details><div data-pages></div>`;
      const items = box.querySelector('[data-items]'), trace = box.querySelector('[data-trace]'), pages = box.querySelector('[data-pages]');
      const append = data => {
        for (const item of data.items || []) {
          const head = `<p>${e(item.kind)} · ${e(item.title || 'not found')} · ${e(item.id)}</p>`;
          items.insertAdjacentHTML('beforeend', head);
          if (item.events?.length) trace.insertAdjacentHTML('beforeend', `${head}<pre>${e(item.events.join('\n'))}</pre>`);
        }
        if (data.before?.length) trace.insertAdjacentHTML('beforeend', `<pre>${e(data.before.join('\n'))}</pre>`);
        pages.querySelector('[data-more]')?.remove();
        if (data.next_cursor) pages.append(loadMore(async () => append(await op('flare_get', {flare_id: id, cursor: data.next_cursor}))));
      };
      append(first);
    });
  }
  function runs() {
    selected = {kind: 'runs'};
    run('runs', 'Runs', () => op('experience_run_get'), (box, data) => {
      const DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'], RUN_STATES = {queued: 'waiting', running: 'running', done: 'finished', abandoned: 'given up'};
      const at = cron => {
        const m = /^(\d{1,2}) (\d{1,2}) \* \* (\*|[0-7])$/.exec(cron || '');
        if (!m) return cron;
        const time = m[2].padStart(2, '0') + ':' + m[1].padStart(2, '0');
        return m[3] === '*' ? `every day at ${time}` : `every ${DAYS[m[3] % 7]} at ${time}`;
      };
      const line = r => `${e(r.workflow)} · ${e(RUN_STATES[r.state] || r.state)} · due ${e(when(r.scheduled_for))}${r.started_at ? ' · started ' + e(when(r.started_at)) : ''}${r.finished_at ? ' · ended ' + e(when(r.finished_at)) : ''}${r.result?.summary ? '\n' + e(r.result.summary) : ''}${r.result?.reason ? '\n' + e(r.result.reason) : ''}${r.result?.skipped ? '\nskipped: ' + e(r.result.skipped) : ''}`;
      const schedule = Object.values(data.schedule || {}).map(x => `${e(x.workflow)} ${e(at(x.cron))}`).join(' · ') || 'Both workflows are switched off.';
      box.innerHTML = `<h2>Runs</h2><p class="overseer-notice">Schedule (${e(data.time_zone)}): ${schedule}\nEach run is a fresh conversation of the Learning Applier; one runs at a time.</p><div class="overseer-run" role="group" aria-label="Run now"></div><p role="status" data-note></p><h3>Running</h3><div data-running></div><h3>Waiting</h3><div data-waiting></div><h3>Finished</h3><div data-finished></div>`;
      const bar = box.querySelector('.overseer-run'), note = box.querySelector('[data-note]');
      for (const [kind, label] of [['extraction', 'Run the experience extraction now'], ['review', 'Run the review and application now']]) {
        const b = Object.assign(document.createElement('button'), {type: 'button', className: 'btn-line btn-sm', textContent: label});
        bar.append(b);
        b.onclick = async () => {
          b.disabled = true;
          try {
            await op('experience_run_request', {kind, idempotency_key: newRequestId()});
            if (!disposed && selected?.kind === 'runs') runs();
          } catch (err) {
            b.disabled = false;
            note.textContent = err.message || 'The run could not be queued.';
          }
        };
      }
      const rows = (items, none) => (items || []).map(r => `<p>${line(r)}</p>`).join('') || `<p class="overseer-notice">${none}</p>`;
      box.querySelector('[data-running]').innerHTML = data.running ? `<p>${line(data.running)}\nFiled so far: ${e(Object.entries(data.running.filed_so_far || {}).map(([k, v]) => v + ' ' + k.replaceAll('_', ' ')).join(', '))}</p>` : '<p class="overseer-notice">Nothing is running.</p>';
      box.querySelector('[data-waiting]').innerHTML = rows(data.waiting, 'Nothing is waiting.');
      box.querySelector('[data-finished]').innerHTML = rows(data.finished, 'No run has finished yet.');
    });
  }
  p.workspaceDispose = () => {
    disposed = true;
    generation++;
    stopSignoff();
  };
  p.overseerOpenDelta = id => delta(id);
  proposals();
}
window.overseerOpenDelta = async id => {
  try {
    await testingModeReady();
    if (!testingModeEnabled()) return void say('Overseer is available in testing mode.');
    const pane = () => typeof _agpad !== 'undefined' && _agpad;
    const fits = p => p && p.workspaceRole === 'learning-applier';
    let p = pane();
    if (!fits(p)) {
      const agent = coreData(await api('/overseer/overview')).overseer?.agent_id;
      if (!agent) throw Error('Overseer is unavailable.');
      if (!await agentsOpen(agent, {view: 'changes'})) return;
      p = pane();
    }
    if (!fits(p)) throw Error('Overseer is unavailable.');
    if (p.view !== 'changes') await agpadSetView(p, 'changes');
    p.overseerOpenDelta?.(id);
  } catch (error) { say(error.message || 'Change unavailable.', {error: true}); }
};
