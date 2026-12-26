// Shared context catch-up for every item; reading never acknowledges a relationship.
const contextRoleLabel = role => String(role || 'related to').replace(/_/g, ' ');
const contextItemType = item => {
  const {material_type: material, subtype, type} = item;
  if (material) return material.charAt(0).toUpperCase() + material.slice(1);
  if (subtype === 'conversation') return 'Conversation';
  return {material: 'Material', topic: 'Topic', task: 'Task', table: 'Table', product: 'Product', person: 'Person', agent: 'Agent'}[type] || type;
};
// Without a project the item stays in Global scope (existing Global surfaces, never selectProject(null)).
async function contextOpenItem(project, item, beforeOpen) {
  if (await beforeOpen?.() === false) return;
  const {type, id, label, resource_type, path} = item;
  if (type === 'task') {
    return taskOpenReference({id, ...(project ? {} : {project_id: null}), label, task_type: item.task_type}, ...(project ? [project] : []));
  }
  if (['email_conversations', 'email_messages'].includes(resource_type)) return historicalEmailOpen(label);
  if (!project) {
    modal({title: esc(label || 'Related item'), stack: true, body: `<p class="muted">${esc(contextItemType(item))}</p>`, actions: []});
    return;
  }
  if (state.project !== project || state.scope === 'global') await selectProject(project);
  const folder = type === 'topic' ? ['context/', /\/_topic\.md$/] : type === 'person' ? ['context/_people/', /\.md$/] : null;
  if (folder && path?.startsWith(folder[0])) {
    state.ctx = path.slice(8).replace(folder[1], '');
    await goTab('context');
  } else if (type === 'person') await editPersonDetails(project, id);
  else {
    await workOpenLink({project, error: error => say(error.message, {error: true})}, {resource_type: resource_type === 'context_entities' ? 'entity' : resource_type,
      resource_id: id, current: {...item, kind: item.kind || item.subtype}, snapshot_json: item});
  }
}
async function contextRelatedChips(host, project, item, beforeOpen) {
  const again = () => contextRelatedChips(host, project, item, beforeOpen);
  const button = () => Object.assign(elt('button', 'btn-line btn-sm', 'Related context'), {type: 'button'});
  // Closes this dialog only once the caller agreed to leave.
  const leave = async () => {
    if (await beforeOpen?.() === false) return false;
    _modal?.close();
  };
  let rows = [], next = null;
  try {
    if (project) ({items: rows, next_cursor: next} = await workCall(project, 'context_reviews_list', {item, include_reviewed: true, limit: 50}));
    else {
      do {
        const page = await workCall(null, 'relationships_list', {item, direction: 'both', include_archived: false, limit: 50, scope: 'global', ...(next ? {cursor: next} : {})});
        rows.push(...page.items);
        next = page.next_cursor;
      } while (next && rows.length < 200);
    }
  } catch (error) {
    if (!host.isConnected) return;
    const retry = button();
    retry.textContent = 'Try again';
    retry.onclick = again;
    host.replaceChildren(elt('span', 'muted', error.message), retry);
    return;
  }
  if (!host.isConnected) return;
  const more = next ? '+' : '';
  const pending = project ? ` · ${rows.filter(row => row.pending).length}${more} pending` : '';
  const count = elt('span', 'muted', `${rows.length}${more} related${pending}`), open = button();
  if (!rows.length) count.dataset.empty = '1';
  const panel = '<div class="context-review-panel">';
  open.onclick = () => modal({stack: true, title: 'Related context',
    body: project ? `${panel}</div>` : `${panel}<div class="context-review-rows"></div></div>`,
    onOpen: el => {
      if (project) return contextReviewPanel(el.querySelector('.context-review-panel'), project, item, {beforeOpen: leave, onChange: again});
      const list = el.querySelector('.context-review-rows');
      if (!rows.length) list.innerHTML = '<p class="muted">No related context.</p>';
      for (const edge of rows) {
        const other = edge.source?.type === item.type && edge.source?.id === item.id ? edge.target_item : edge.source_item;
        const article = Object.assign(document.createElement('article'), {className: 'context-relation'});
        article.innerHTML = `<div class="context-relation-heading"><button type="button" class="context-source"${other ? '' : ' disabled'}>${esc(other?.label || 'Unavailable context')}</button></div><div class="context-relation-role">${esc(contextRoleLabel(edge.role))}${other ? ` · ${esc(contextItemType(other))}` : ''}</div>${edge.context ? `<p>${esc(edge.context)}</p>` : ''}`;
        article.querySelector('.context-source').onclick = () => contextOpenItem(null, other, leave).catch(error => say(error.message, {at: article, error: true}));
        list.append(article);
      }
    }});
  host.replaceChildren(count, open);
}
async function contextReviewPanel(host, project, item, options = {}) {
  let cursor = null, generation = 0;
  const button = (classes, text, data = '') => `<button type="button" class="btn-${classes}" ${data}>${text}</button>`;
  host.innerHTML = `<div class="context-review-toolbar"><label><input type="checkbox" class="context-reviewed"> Include reviewed</label>${button('line btn-sm context-refresh', 'Refresh')}</div><div class="ferr context-review-error" role="alert" hidden></div><div class="context-review-rows"></div>${button('line btn-sm context-review-more', 'More context', 'hidden')}`;
  const find = name => host.querySelector(`.context-${name}`);
  const list = find('review-rows'), problem = find('review-error'), reviewed = find('reviewed'), moreButton = find('review-more');
  const fail = error => {
    if (!host.isConnected) return;
    problem.textContent = error.message || String(error);
    problem.hidden = false;
  };
  async function load(more = false) {
    const mine = ++generation;
    try {
      const data = await workCall(project, 'context_reviews_list', {item, include_reviewed: reviewed.checked, limit: 50, ...(more && cursor ? {cursor} : {})});
      if (!host.isConnected || mine !== generation) return;
      cursor = data.next_cursor;
      problem.hidden = true;
      if (!more) {
        list.replaceChildren();
        if (!data.items.length) list.innerHTML = `<p class="muted">${reviewed.checked ? 'No related context.' : 'No pending context.'}</p>`;
      }
      for (const row of data.items) list.appendChild(card(row, data.item_revision));
      moreButton.hidden = !cursor;
    } catch (error) { fail(error); }
  }
  function reviewLine(review) {
    const result = {pending: 'Reopened', incorporated: 'Incorporated'}[review.result] || 'No change needed';
    return `<strong>${esc(result)}</strong> · ${esc(review.actor?.name || '')} · ${esc(workDate(review.created_at))}<p>${esc(review.explanation)}</p>`;
  }
  function card(row, itemRevision) {
    const source = row.source_item, latest = row.latest_review;
    const article = Object.assign(document.createElement('article'), {className: 'context-relation'});
    article.dataset.relationshipId = row.relationship_id;
    const result = (classes, value, text) => button(`${classes} btn-sm`, text, `data-result="${value}"`);
    const actions = row.pending ? result('main', 'incorporated', 'Incorporated') + result('line', 'no_change', 'No change needed') : result('line', 'pending', 'Reopen');
    const material = source?.material_type ? `<div class="context-relation-role context-material-label">${esc([source.origin, ...(source.tags || [])].filter(Boolean).join(' · '))}</div>` : '';
    const paragraph = text => text ? `<p>${esc(text)}</p>` : '';
    article.innerHTML = `<div class="context-relation-heading"><button type="button" class="context-source" ${source ? '' : 'disabled'}>${esc(source?.label || 'Unavailable context')}</button><span class="context-review-state">${row.pending ? 'Pending' : 'Reviewed'}</span></div>
<div class="context-relation-role">${esc(row.direction === 'incoming' ? 'Incoming' : 'Outgoing')} · ${esc(contextRoleLabel(row.role))}${source ? ` · ${esc(contextItemType(source))}` : ''}</div>
${material}
${paragraph(row.context)}${paragraph(source?.summary)}
${latest ? `<div class="context-last-review">${reviewLine(latest)}</div>` : ''}
<label class="context-review-explanation">Explanation<textarea class="inp" rows="2" maxlength="4000" ${row.available ? '' : 'disabled'}></textarea></label>
<div class="context-review-actions">${actions}${button('line btn-sm context-history', 'Review history')}</div><div class="context-review-history" hidden></div>`;
    article.querySelector('.context-source').onclick = () => contextOpenItem(project, source, options.beforeOpen).catch(fail);
    const explanationBox = article.querySelector('textarea'), buttons = [...article.querySelectorAll('[data-result]')];
    const enable = () => {
      for (const control of buttons) control.disabled = !row.available || !explanationBox.value.trim();
    };
    const unlock = () => {
      explanationBox.disabled = false;
      enable();
    };
    explanationBox.oninput = enable;
    enable();
    let sent;
    for (const control of buttons) {
      control.onclick = async () => {
        const explanation = explanationBox.value.trim();
        if (!explanation) return;
        for (const other of buttons) other.disabled = true;
        explanationBox.disabled = true;
        const {relationship_id, relationship_revision, review_revision, source_token} = row;
        const observed = {relationship_id, relationship_revision, review_revision, source_token};
        try {
          if (await options.beforeReview?.() === false) return unlock();
          const value = control.dataset.result, reopen = value === 'pending';
          const operation = reopen ? 'context_review_reopen' : 'context_review';
          const args = reopen ? {item, ...observed, explanation} : {item, items: [{...observed, result: value, explanation}]};
          const signature = JSON.stringify({operation, args, itemRevision});
          if (sent?.signature !== signature) sent = {signature, key: newRequestId()};
          await workCall(project, operation, args, {expected_revision: itemRevision, idempotency_key: sent.key});
          await load();
          await options.onChange?.();
        } catch (error) {
          fail(error);
          unlock();
        }
      };
    }
    const history = article.querySelector('.context-review-history');
    async function loadHistory(from) {
      const data = await workCall(project, 'context_reviews_history', {item, relationship_id: row.relationship_id, limit: 50, ...(from ? {cursor: from} : {})});
      if (!article.isConnected) return;
      history.insertAdjacentHTML('beforeend', data.reviews.map(review => `<div>${reviewLine(review)}</div>`).join('') || '<p class="muted">No previous reviews.</p>');
      if (!data.next_cursor) return;
      const older = Object.assign(elt('button', 'btn-line btn-sm', 'Older reviews'), {type: 'button'});
      older.onclick = async () => {
        older.disabled = true;
        try {
          await loadHistory(data.next_cursor);
          older.remove();
        } catch (error) {
          older.disabled = false;
          fail(error);
        }
      };
      history.appendChild(older);
    }
    article.querySelector('.context-history').onclick = async () => {
      history.hidden = !history.hidden;
      if (history.hidden) return;
      try {
        history.replaceChildren();
        await loadHistory();
      } catch (error) { fail(error); }
    };
    return article;
  }
  reviewed.onchange = () => load();
  moreButton.onclick = () => load(true);
  find('refresh').onclick = () => load();
  await load();
}
