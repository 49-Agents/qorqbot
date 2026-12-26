const sgAttention = { projects: [], urgent: [], deliveries: [], loading: false, error: null };
const SG_BELL = '<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9ZM10 21h4"/></svg>';
// Mount the existing signoff renderer in the shared Focus surface.
window.sgFocusOpen = (title, options, afterClose) => window.focusExpansion.open({title, mount(host, session) {
  let view, confirmation = null;
  const surface = host.closest('.agfocus-surface');
  surface?.classList.add('agfocus-signoff-open');
  if (options.item) surface?.classList.add('agfocus-review-open');
  const notice = document.createElement('p'); notice.className='sg-notice'; notice.setAttribute('role','status'); notice.hidden=true;
  const prompt = document.createElement('div'); prompt.className='sg-focus-confirm'; prompt.hidden=true;
  const body = document.createElement('div'); body.className='sg-focus';
  host.append(notice, prompt, body);
  const finish = answer => { prompt.hidden=true; prompt.replaceChildren(); const resolve=confirmation; confirmation=null; resolve?.(answer); };
  const confirmExecutionCancel = () => {
    if (confirmation) return Promise.resolve(false);
    prompt.hidden=false;
    const text=document.createElement('p'); text.textContent='Request cancellation? Work that has already started may still need reconciliation.';
    const cancel=document.createElement('button'); cancel.type='button'; cancel.className='btn-line'; cancel.textContent='Keep execution'; cancel.onclick=()=>finish(false);
    const confirm=document.createElement('button'); confirm.type='button'; confirm.className='btn-main'; confirm.textContent='Confirm cancellation'; confirm.onclick=()=>finish(true);
    prompt.append(text,cancel,confirm); cancel.focus();
    return new Promise(resolve=>{confirmation=resolve;});
  };
  view=sgCreateView({...options, focusLayout:true, active:()=>session.isCurrent() && body.isConnected, body:()=>body, confirmExecutionCancel,
    onSelectedItem(item) {
      if (options.item) session.setTitle?.(item.title || item.preview?.title || title);
      options.onSelectedItem?.(item);
    }});
  session.setBeforeLeave(async()=>{
    if (confirmation) { notice.textContent='Finish or cancel the confirmation first.'; notice.hidden=false; return false; }
    if (view.hasPendingWrite()) { notice.textContent='Finish or check the pending signoff operation before leaving.'; notice.hidden=false; return false; }
    // Leaving with an edit open saves it first instead of blocking; only a save that fails keeps the card, with the reason shown.
    if (view.hasUnsaved()) {
      notice.textContent='Saving your edits…'; notice.hidden=false;
      let saved = false;
      try { saved = await view.save(); } catch (_) { saved = false; }
      if (!saved || view.hasUnsaved() || view.hasPendingWrite()) { notice.textContent='Your edits could not be saved, so they are kept here. Fix them or discard, then leave.'; notice.hidden=false; return false; }
      notice.hidden=true;
    }
    return true;
  });
  view.paint();
  return ()=>{finish(false);view.dispose();surface?.classList.remove('agfocus-signoff-open');surface?.classList.remove('agfocus-review-open');afterClose?.();};
}});
window.sgAttentionNavigate = async (slug, id) => {
  if (typeof embeddedAgentPane !== 'undefined' && embeddedAgentPane) {
    try {
      if (parent === window || typeof parent.sgAttentionNavigate !== 'function') throw new Error('The Focus pane is unavailable.');
      return await parent.sgAttentionNavigate(slug || null, id || null);
    } catch (error) { throw new Error(error?.message || 'The Focus pane is unavailable.'); }
  }
  await Promise.resolve();
  return sgFocusOpen('Signoffs', {workspace:()=>slug || 'scope:global', global:!slug,
    ...(id?{item:()=>({id,projectId:slug ? (state.projects.find(b=>b.slug===slug)?.id || state.projects.find(b=>b.slug===slug)?.project_id) : null})}:{})});
};
// The newest delivery is announced on the desktop once; an urgent one sounds on its own (sgUrgentRing).
let sgAnnounced = '';
function sgAnnounceDelivery() {
  const delivery = sgAttention.deliveries.at(-1);
  if (!delivery || delivery.id===sgAnnounced) return;
  sgAnnounced=delivery.id;
  if (sgUrgentRing(delivery) || typeof desktopNotify==='undefined') return;
  const row=delivery.items[0], individual=delivery.kind==='individual', reading=individual && row.input?.kind==='acknowledge';
  const waiting=`${delivery.items.length} signoffs need your response`;
  desktopNotify.send({kind:'signoffs', title:individual?row.title:'Waiting on you',
    body:individual?row.attention?.reason||(reading?'For your attention':row.project_name||''):waiting, tag:'signoff:'+delivery.id});
}
// An urgent Signoff sounds and notifies the desktop once in this browser (js/urgent-alert.js), never as an ordinary notice too.
// True for an urgent one, whether or not this call sounded it.
function sgUrgentRing(delivery) {
  const row=delivery?.kind==='individual' ? delivery.items?.[0] : null;
  if (!row?.attention?.urgent || typeof urgentAlert==='undefined') return false;
  urgentAlert.ring({key:'signoff:'+delivery.id, title:'Urgent: '+row.title, body:row.attention?.reason||row.project_name||'', tag:'signoff:'+delivery.id});
  return true;
}
// A hidden tab with Signoffs off for desktop notifications reads only the deliveries, for an urgent one to sound; the strip and
// its notice wait for the return to the tab.
async function sgUrgentCheck() {
  try { for (const delivery of coreData(await api('/me/attention/deliveries')).items || []) sgUrgentRing(delivery); }
  catch (_) { /* The next minute reads again. */ }
}
window.sgAttentionRefresh = async () => {
  if (sgAttention.loading) return;
  sgAttention.loading=true;
  try {
    const [overview, deliveries] = await Promise.all([api('/me/attention'), api('/me/attention/deliveries')]);
    Object.assign(sgAttention,coreData(overview),{deliveries:coreData(deliveries).items,error:null});
    // Every urgent delivery sounds, not only the one the notice shows.
    for (const delivery of sgAttention.deliveries || []) sgUrgentRing(delivery);
    sgAnnounceDelivery();
    window.sgAttentionViewsPaint?.();
  } catch (error) { sgAttention.error=error; }
  finally { sgAttention.loading=false; }
};
// Stage 2 PR6: push replaces the 15s poll; the focus handler stays (a
// backgrounded tab can miss its own change-feed connection's relevance while
// unfocused), and the 60s safety poll bounds staleness if an event is missed.
if (typeof embeddedAgentPane === 'undefined' || !embeddedAgentPane) {
  // Coming back to the tab (focus, visibility, the events held back while hidden) reads once; a hidden tab reads on the timer
  // only while signoffs are on for desktop notifications, and otherwise reads the deliveries alone, for urgent ones.
  onChange(['signoffs'], null, sgAttentionRefresh);
  setInterval(() => { if (!tabHiddenFor('signoffs')) sgAttentionRefresh(); else void sgUrgentCheck(); }, 60000);
  onTabBack(sgAttentionRefresh);
  sgAttentionRefresh();
}
