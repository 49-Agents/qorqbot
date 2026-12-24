const sgAttention = { projects: [], urgent: [], deliveries: [], loading: false, error: null };
const SG_BELL = '<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9ZM10 21h4"/></svg>';
window.sgAttentionBadge = slug => {
  const row = sgAttention.projects.find(b => b.slug === slug);
  return row?.total ? `<span class="sg-attention-badge${row.urgent ? ' urgent' : ''}" aria-label="${row.total} waiting items${row.urgent ? ', urgent or blocking signoffs' : ''}">${row.total}</span>` : '';
};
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
    const cancel=document.createElement('button'); cancel.type='button'; cancel.className='quiet'; cancel.textContent='Keep execution'; cancel.onclick=()=>finish(false);
    const confirm=document.createElement('button'); confirm.type='button'; confirm.className='danger'; confirm.textContent='Confirm cancellation'; confirm.onclick=()=>finish(true);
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
const SG_CLIPBOARD = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="#eee" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="8" y="2" width="8" height="4" rx="1"/><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/><path d="m9 14 2 2 4-4"/></svg>';
window.sgAttentionNavigate = async (slug, id) => {
  if (typeof embeddedAgentPane !== 'undefined' && embeddedAgentPane) {
    try {
      if (parent === window || typeof parent.sgAttentionNavigate !== 'function') throw new Error('The Focus pane is unavailable.');
      return await parent.sgAttentionNavigate(slug || null, id || null);
    } catch (error) { throw new Error(error?.message || 'The Focus pane is unavailable.'); }
  }
  await Promise.resolve();
  return sgFocusOpen('Signoffs', {workspace:()=>slug || 'scope:global', global:!slug, execution:true,
    ...(id?{item:()=>({id,projectId:slug ? (state.projects.find(b=>b.slug===slug)?.id || state.projects.find(b=>b.slug===slug)?.project_id) : null})}:{})});
};
function sgAttentionPaint() {
  const urgent = sgAttention.urgent.length > 0;
  const b = sgAttention.projects.find(b => b.slug === (state.scope === 'global' ? null : state.project));
  const count = state.scope === 'global' ? sgAttention.projects.reduce((sum, row) => sum + (row.signoffs || 0), 0) : b?.signoffs ?? 0;
  const scopeUrgent = state.scope === 'global' ? urgent : !!b?.urgent;
  // Reports to read are not decisions: they show a quiet count only when nothing is waiting for a decision.
  const toRead = state.scope === 'global' ? sgAttention.projects.reduce((sum, row) => sum + (row.to_read || 0), 0) : b?.to_read ?? 0;
  const tab = document.querySelector('#taskspanel .ttab[data-v="signoffs"]');
  if (tab) {
    tab.querySelector('.sg-signoff-count')?.remove();
    if (!count && toRead) tab.insertAdjacentHTML('beforeend', `<span class="sg-signoff-count to-read" aria-label="${toRead} for your attention">${toRead}</span>`);
    if (count) tab.insertAdjacentHTML('beforeend', `<span class="sg-signoff-count${scopeUrgent ? ' urgent' : ''}" aria-label="${count} waiting signoffs${scopeUrgent ? ', urgent or blocking signoffs' : ''}">${count}</span>`);
  }
  let host = document.querySelector('#sg-toast-host');
  if (!host) {
    host = document.createElement('div'); host.id='sg-toast-host'; host.setAttribute('aria-live','polite');
    (document.querySelector('#toasts') || document.body).append(host);
    const current = () => sgAttention.deliveries.find(d=>d.id===host.dataset.delivery);
    // Delivery dismissal and snooze go to the server only from the context menu; opening never approves or dismisses.
    // The exact delivery and signoff are captured when the menu opens, so a refresh cannot retarget the action.
    const inflight = new Set();
    const update = async (action, deliveryId, signoffId) => {
      const key=action+':'+deliveryId; if (inflight.has(key)) return;
      inflight.add(key);
      try {
        if (action==='dismiss') coreData(await post(`/me/attention/deliveries/${encodeURIComponent(deliveryId)}/dismiss`,{}));
        else coreData(await post(`/me/attention/signoffs/${encodeURIComponent(signoffId)}/snooze`, {until:new Date(Date.now()+4*3600000).toISOString()}));
        await sgAttentionRefresh();
      } catch (error) { toast(error.message || 'Could not update notification.'); }
      finally { inflight.delete(key); }
    };
    const open = async (slug, id) => {
      try { await sgAttentionNavigate(slug || null, id || null); }
      catch (error) { toast(error.message || 'Could not open the signoff.'); }
    };
    // A grouped delivery spanning projects lists its captured proposals in one Focus expansion.
    const openGroup = items => window.focusExpansion.open({title:'Signoffs', mount(box, session) {
      const projects=new Map();
      for (const item of items) { const key=item.project_slug || ''; if (!projects.has(key)) projects.set(key,{name:item.project_name || 'Global', items:[]}); projects.get(key).items.push(item); }
      for (const [slug, project] of projects) {
        const heading=document.createElement('h3'); heading.className='sg-group-title'; heading.textContent=project.name;
        const list=document.createElement('div'); list.className='sg-group-list';
        for (const item of project.items) {
          const button=document.createElement('button'); button.type='button'; button.className='quiet sg-group-item'; button.textContent=item.title;
          button.onclick=()=>{ if (session.isCurrent()) void open(slug, item.id); };
          list.append(button);
        }
        box.append(heading, list);
      }
    }});
    const activate = async () => {
      const delivery=current(); if (!delivery) return;
      if (delivery.kind==='individual') {
        const item=delivery.items[0];
        return open(item.project_slug, item.id);
      }
      const items=delivery.items.map(item=>({id:item.id, title:item.title, project_slug:item.project_slug, project_name:item.project_name}));
      const slugs=new Set(items.map(item=>item.project_slug || ''));
      if (slugs.size===1) return open([...slugs][0], null);
      try { await openGroup(items); } catch (error) { toast(error.message || 'Could not open the signoffs.'); }
    };
    let keyMenuAt = 0;
    const showMenu = (pill, x, y) => {
      const delivery=current(); if (!delivery) return;
      const deliveryId=delivery.id, signoffId=delivery.items[0].id;
      const items=[{icon:SG_BELL, label:'Dismiss notification', onClick:()=>void update('dismiss', deliveryId, signoffId)}];
      if (delivery.kind==='individual') items.push({icon:SG_BELL, label:'Snooze 4 hours', onClick:()=>void update('snooze', deliveryId, signoffId)});
      ctxMenu(x, y, items);
    };
    // The close button dismisses the delivery like the menu's "Dismiss notification"; the card goes at once.
    host._hide = id => {
      host._hidden=id; clearTimeout(host._timer);
      const pill=host.firstElementChild;
      if (!pill) return host.replaceChildren();
      pill.classList?.add('out');
      setTimeout(() => { if (host._hidden===id && host.dataset.delivery===id) host.replaceChildren(); }, 260);
    };
    host.addEventListener('click', event => {
      if (event.target.closest('.toast-x')) {
        event.stopPropagation?.();
        const delivery=current(); if (!delivery) return;
        host._hide(delivery.id); void update('dismiss', delivery.id, delivery.items[0].id);
        return;
      }
      if (event.target.closest('.sg-toast')) void activate();
    });
    host.addEventListener('keydown', event => {
      const pill=event.target.closest('.sg-toast');
      if (!pill || event.target!==pill) return;
      if (['Enter',' '].includes(event.key)) { event.preventDefault(); void activate(); }
      else if (event.key==='ContextMenu' || (event.key==='F10' && event.shiftKey)) {
        event.preventDefault(); keyMenuAt=Date.now();
        const rect=pill.getBoundingClientRect(); showMenu(pill, rect.left, rect.bottom);
      }
    });
    host.addEventListener('contextmenu', event => {
      const pill=event.target.closest('.sg-toast'); if (!pill) return;
      event.preventDefault();
      if (Date.now()-keyMenuAt<500) return;
      const rect=pill.getBoundingClientRect(), keyboard=!event.clientX && !event.clientY;
      showMenu(pill, keyboard ? rect.left : event.clientX, keyboard ? rect.bottom : event.clientY);
    });
  }
  const delivery = sgAttention.deliveries.at(-1);   // the newest: an older one still open never hides it
  if (!delivery) { clearTimeout(host._timer); host.replaceChildren(); delete host.dataset.delivery; return; }
  // A card closes itself after the notes' 10 seconds and stays closed in this tab until a new delivery arrives;
  // the delivery itself stays open on the server.
  if (host._hidden===delivery.id) { if (host.children.length) host.replaceChildren(); host.dataset.delivery=delivery.id; return; }
  const identity=JSON.stringify(delivery);
  if (host._identity===identity && host.children.length) return;
  host._identity=identity; host.dataset.delivery=delivery.id;
  clearTimeout(host._timer);
  host._timer=setTimeout(() => { if (host.dataset.delivery===delivery.id) host._hide(delivery.id); }, typeof NOTE_MS==='number' ? NOTE_MS : 10000);
  const row=delivery.items[0], individual=delivery.kind==='individual';
  // Something to read is announced as that, and a tab to act in as that, never as an approval.
  const reading=individual && row.input?.kind==='acknowledge', browser=individual && row.input?.kind==='browser_action';
  const heading=reading?'For your attention':browser?'Browser action needed':'Approval needed';
  const icon=browser && typeof CHAT_VIEW_ICONS==='object' && CHAT_VIEW_ICONS.browser ? CHAT_VIEW_ICONS.browser : SG_CLIPBOARD;
  const title=individual ? row.title : `${delivery.items.length} signoffs need your response`;
  const notice={title:individual?row.title:'Waiting on you',
    body:reading?(row.attention?.reason||'For your attention'):individual?(row.attention?.reason||row.project_name||''):`${delivery.items.length} signoffs need your response`,tag:'signoff:'+delivery.id};
  if(!sgUrgentRing(delivery) && typeof desktopNotify!=='undefined')desktopNotify.send({kind:'signoffs',...notice});
  // Share the reply notification card styling; signoff delivery and decision behavior stay independent.
  host.innerHTML=`<div class="toast reply-toast sg-toast has-x" role="button" tabindex="0" aria-keyshortcuts="Shift+F10" aria-label="${heading}: ${esc(title)}. Press Shift+F10 for dismiss and snooze options."><span class="reply-icon" aria-hidden="true">${icon}</span><span class="reply-copy"><span class="reply-name">${heading}</span><span class="reply-preview">${esc(title)}</span></span><button type="button" class="toast-x" aria-label="Dismiss notification">${SVG_X}</button></div>`;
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
    sgAttentionPaint();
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
  window.addEventListener('hashchange',sgAttentionPaint);
  sgAttentionRefresh();
}
