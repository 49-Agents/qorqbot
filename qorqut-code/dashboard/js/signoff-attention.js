const sgAttention = {projects: [], urgent: [], deliveries: [], loading: false, error: null};
const SG_BELL = '<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9ZM10 21h4"/></svg>';

window.sgFocusOpen = (title, options, afterClose) => window.focusExpansion.open({title, mount(host, session) {
  let view, pending = null;  // resolver of the open cancel prompt
  const surface = host.closest('.agfocus-surface');
  surface?.classList.add('agfocus-signoff-open');
  if (options.item) surface?.classList.add('agfocus-review-open');
  const make = (tag, props) => Object.assign(document.createElement(tag), props);
  const notice = make('p', {className: 'sg-notice', hidden: true});
  notice.setAttribute('role', 'status');
  const prompt = make('div', {className: 'sg-focus-confirm', hidden: true});
  const body = make('div', {className: 'sg-focus'});
  host.append(notice, prompt, body);
  const finish = answer => {
    prompt.hidden = true;
    prompt.replaceChildren();
    const resolve = pending;
    pending = null;
    resolve?.(answer);
  };
  const confirmExecutionCancel = () => {
    if (pending) return Promise.resolve(false);
    prompt.hidden = false;
    const question = make('p', {textContent: 'Request cancellation? Work that has already started may still need reconciliation.'});
    const [keep, confirm] = [['btn-line', 'Keep execution', false], ['btn-main', 'Confirm cancellation', true]]
      .map(([className, textContent, answer]) => make('button', {type: 'button', className, textContent, onclick: () => finish(answer)}));
    prompt.append(question, keep, confirm);
    keep.focus();
    return new Promise(resolve => { pending = resolve; });
  };
  view = sgCreateView({...options, focusLayout: true, active: () => session.isCurrent() && body.isConnected, body: () => body, confirmExecutionCancel,
    onSelectedItem(item) {
      if (options.item) session.setTitle?.(item.title || item.preview?.title || title);
      options.onSelectedItem?.(item);
    }});
  const stay = text => { notice.textContent = text; notice.hidden = false; return false; };
  session.setBeforeLeave(async () => {
    if (pending) return stay('Finish or cancel the confirmation first.');
    if (view.hasPendingWrite()) return stay('Finish or check the pending signoff operation before leaving.');
    if (!view.hasUnsaved()) return true;
    // an open edit is saved rather than blocking the leave
    stay('Saving your edits…');
    let saved = false;
    try { saved = await view.save(); } catch (_) { /* reported below */ }
    if (!saved || view.hasUnsaved() || view.hasPendingWrite())
      return stay('Your edits could not be saved, so they are kept here. Fix them or discard, then leave.');
    notice.hidden = true;
    return true;
  });
  view.paint();
  return () => {
    finish(false);
    view.dispose();
    surface?.classList.remove('agfocus-signoff-open');
    surface?.classList.remove('agfocus-review-open');
    afterClose?.();
  };
}});

window.sgAttentionNavigate = async (slug, id) => {
  if (typeof embeddedAgentPane !== 'undefined' && embeddedAgentPane) {
    try {
      if (parent === window || typeof parent.sgAttentionNavigate !== 'function') throw new Error();
      return await parent.sgAttentionNavigate(slug || null, id || null);
    } catch (error) { throw new Error(error?.message || 'The Focus pane is unavailable.'); }
  }
  await Promise.resolve();
  const item = () => {
    const project = slug ? state.projects.find(b => b.slug === slug) : null;
    return {id, projectId: slug ? project?.id || project?.project_id : null};
  };
  return sgFocusOpen('Signoffs', {workspace: () => slug || 'scope:global', global: !slug, ...(id ? {item} : {})});
};

let sgAnnounced = '';
function sgAnnounceDelivery() {
  const delivery = sgAttention.deliveries.at(-1);
  if (!delivery || delivery.id === sgAnnounced) return;
  sgAnnounced = delivery.id;
  if (sgUrgentRing(delivery) || typeof desktopNotify === 'undefined') return;
  const row = delivery.items[0], single = delivery.kind === 'individual';
  const reason = () => row.attention?.reason || (row.input?.kind === 'acknowledge' ? 'For your attention' : row.project_name || '');
  desktopNotify.send({kind: 'signoffs', title: single ? row.title : 'Waiting on you',
    body: single ? reason() : `${delivery.items.length} signoffs need your response`, tag: 'signoff:' + delivery.id});
}
// True for an urgent delivery, rung now or earlier: it gets no ordinary notification as well.
function sgUrgentRing(delivery) {
  const row = delivery?.kind === 'individual' ? delivery.items?.[0] : null;
  if (!row?.attention?.urgent || typeof urgentAlert === 'undefined') return false;
  const key = 'signoff:' + delivery.id;
  urgentAlert.ring({key, title: 'Urgent: ' + row.title, body: row.attention.reason || row.project_name || '', tag: key});
  return true;
}
// For a hidden tab with signoff notifications off: only urgent deliveries matter there.
async function sgUrgentCheck() {
  try { for (const delivery of coreData(await api('/me/attention/deliveries')).items || []) sgUrgentRing(delivery); }
  catch (_) { /* the next minute reads again */ }
}
window.sgAttentionRefresh = async () => {
  if (sgAttention.loading) return;
  sgAttention.loading = true;
  try {
    const [overview, deliveries] = await Promise.all([api('/me/attention'), api('/me/attention/deliveries')]);
    Object.assign(sgAttention, coreData(overview), {deliveries: coreData(deliveries).items, error: null});
    for (const delivery of sgAttention.deliveries || []) sgUrgentRing(delivery);
    sgAnnounceDelivery();
    window.sgAttentionViewsPaint?.();
  } catch (error) { sgAttention.error = error; }
  finally { sgAttention.loading = false; }
};

if (typeof embeddedAgentPane === 'undefined' || !embeddedAgentPane) {
  onChange(['signoffs'], null, sgAttentionRefresh);
  // the poll bounds staleness when a change event is missed
  setInterval(() => { if (!tabHiddenFor('signoffs')) sgAttentionRefresh(); else void sgUrgentCheck(); }, 60000);
  onTabBack(sgAttentionRefresh);
  sgAttentionRefresh();
}
