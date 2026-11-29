// Shared owner queue. Message read cursors and Signoff decisions remain independent.
const attentionQueue=(()=>{
  const visibleLimit=6;
  let items=[],loading=false,error='',timer,loadPromise=null,loadAgain=false,generation=0,saving=0,refreshAfterSave=false,writes=Promise.resolve();
  let queueRows=[];
  // Calendar events join the strip an hour before they start and leave it two hours after they end, or when the owner discards
  // them (saved on the server). The minute signoff refresh repaints, so a chip leaves within a minute of its retire time.
  let calendarRows=[],calendarCalendars=[],calendarError='',calendarLoaded=false,discardedKeys=new Set();
  const pendingDiscards=new Set();
  const mounts=new Set(),lists=new Set(),acknowledged=new Set(),signoffMounts=new Map();
  // Signoffs the owner just marked unread from the strip, shown unread until the server answers.
  const pendingUnread=new Set();
  let queueOkAt=0;
  let signoffs=[],scheduledStrip=[],signoffsLoading=false,signoffsError='';
  // Due reminders addressed to the owner. Opening or reading one never changes it; only an explicit dismiss/snooze/cancel does.
  let dueReminders=[],remindersError='',recoveryCount=0,recoveryError=false,recoveryGeneration=0;
  async function refreshReminderRecovery(){
    const request=++recoveryGeneration; recoveryCount=0; recoveryError=false; paintSignoffs();
    try { const owner=await remVerifiedOwner(); if(request===recoveryGeneration) recoveryCount=[...remAttempts.values()].filter(a=>a.owner===owner).length; }
    catch (_) { if(request===recoveryGeneration) recoveryError=remAttempts.size>0; }
    if(request===recoveryGeneration)paintSignoffs();
  }
  let selected = null;
  const resolved = new Set();
  const entryKey = entry => `${entry.kind}:${entry.id}`;
  const occurrenceKey = entry => entry.kind === 'signoff'
    ? `${entryKey(entry)}:${entry.item.proposal_revision}:${entry.item.payload_hash}`
    : `${entryKey(entry)}:${entry.item.occurrence_id}`;
  const entries = () => [
    ...[...dueReminders].sort((a,b)=>(Date.parse(a.due_at || a.at)||0)-(Date.parse(b.due_at || b.at)||0))
      .map(item=>({kind:'reminder',id:item.reminder_id,item})),
    ...[...signoffs.filter(s=>!toRead(s)),...signoffs.filter(toRead)]
      .map(item=>({kind:'signoff',id:item.id,item})),
    ...scheduledStrip.map(item=>({kind:'signoff',id:item.id,item})),
  ];
  const chipKey = chip => chip.dataset.reminderKey ? `reminder:${chip.dataset.reminderKey}` : `signoff:${chip.dataset.signoffKey}`;
  const signoffScheduleKey = signoff => signoff.scheduleKey ? ` data-schedule-key="${esc(signoff.scheduleKey)}"` : '';
  function paintSelection() {
    for (const host of signoffMounts.keys()) for (const chip of host.querySelectorAll?.('[data-signoff-key],[data-reminder-key]') || []) {
      if (selected?.host === host && selected.key === chipKey(chip)) chip.setAttribute('aria-current','true');
      else chip.removeAttribute('aria-current');
    }
  }
  function clearSelection(session) {
    if (selected !== session) return;
    selected = null; paintSelection();
  }
  async function finishEntry(session) {
    if (session.resolved) return;
    session.resolved = true;
    const before = entries(), order = before.some(entry=>entryKey(entry)===session.key) ? before.map(entryKey) : session.order;
    const index = order.indexOf(session.key);
    resolved.add(occurrenceKey(session.entry));
    dueReminders = dueReminders.filter(item=>!resolved.has(occurrenceKey({kind:'reminder',id:item.reminder_id,item})));
    signoffs = signoffs.filter(item=>!resolved.has(occurrenceKey({kind:'signoff',id:item.id,item})));
    paintSignoffs();
    await session.opening;
    // A late completion never takes over another selection, a closed surface, or a hidden tab.
    if (selected === session && session.host.isConnected && session.handle?.isCurrent?.() && !document.hidden) {
      await session.handle.close();
      if (!session.handle.isCurrent() && (!selected || selected === session)) {
        clearSelection(session);
        const pending = entries(), candidates = [...order.slice(index+1),...order.slice(0,index)];
        const next = candidates.map(key=>pending.find(entry=>entryKey(entry)===key)).find(Boolean) || pending[0];
        if (next) await selectEntry(next,session.host);
        else if (!signoffsError && !remindersError) toast('All caught up.');
      }
    }
    void refreshSignoffs(false,[session.entry.kind==='reminder'?'reminders':'signoffs']); void refresh();
  }
  function selectedSignoff(session,item) {
    if (session.resolved || !item) return;
    const next = {kind:'signoff',id:item.id,item};
    if (occurrenceKey(next) !== occurrenceKey(session.entry)) {
      const oldKey = session.key, index = signoffs.findIndex(s=>s.id===session.entry.id);
      resolved.add(occurrenceKey(session.entry));
      signoffs = signoffs.filter(s=>s.id!==session.entry.id && s.id!==item.id);
      session.entry = next; session.key = entryKey(next);
      session.order = session.order.map(key=>key===oldKey?session.key:key);
      if (item.state === 'pending') signoffs.splice(index<0?signoffs.length:index,0,item);
      paintSignoffs();
    }
  }
  async function selectEntry(entry,host) {
    if (selected?.host === host && selected.key === entryKey(entry) && selected.handle?.isCurrent?.()) return;
    const previous = selected, session = {entry,host,key:entryKey(entry),order:entries().map(entryKey),handle:null};
    selected = session; paintSelection();
    const hooks = {onClose:()=>clearSelection(session),onResolved:()=>void finishEntry(session),onSelectedItem:item=>selectedSignoff(session,item)};
    session.opening = (async()=>{
      const item = entry.item, mount = signoffMounts.get(host);
      if (entry.kind === 'reminder') return remindersOpenDetail(item,{onClose:hooks.onClose,onChange:(next,op)=>{
        if (next && (next.state !== 'due' || next.occurrence_id !== item.occurrence_id)) hooks.onResolved();
        if (op !== 'reminders_get') void refreshSignoffs(false,['reminders']);
      }});
      // A queue row carries `project_id` (null in Global scope); the Signoff panel compares the review project.
      const project = item.project_id ?? item.review_project_id ?? null;
      if (mount?.opener) return mount.opener({type:'signoff',id:item.id,title:item.title,label:item.title,
        review_project_id:project,project_id:project,
        category:item.category,review_scope:item.review_scope,status_revision:item.status_revision},hooks);
      return sgFocusOpen(item.title || 'Signoff',{workspace:()=> 'scope:global',global:true,
        category:item.category,item:()=>({id:session.entry.id,projectId:session.entry.item.project_id ?? session.entry.item.review_project_id ?? null}),
        waitingOnly:false,execution:true,onResolved:hooks.onResolved,onSelectedItem:hooks.onSelectedItem,
        ...(item.proposal_revision != null && item.payload_hash ? {expectedBinding:{signoff_id:item.id,
          proposal_revision:item.proposal_revision,payload_hash:item.payload_hash,actionable:item.actionable!==false}} : {})},
        ()=>{hooks.onClose();void refreshSignoffs(false,['signoffs']);});
    })();
    try {
      session.handle = await session.opening;
      if (!session.handle && selected === session) { selected = previous?.handle?.isCurrent?.()?previous:null; paintSelection(); }
      else session.handle?.onDispose?.(hooks.onClose);
    } catch (error) {
      if (selected === session) { selected = previous?.handle?.isCurrent?.()?previous:null; paintSelection(); }
      toast(error.message);
    }
  }
  const reminderIcon=typeof SG_BELL==='string' ? SG_BELL : '';
  const viewedIds=item=>item.viewed_ids?.length?item.viewed_ids:[item.id];
  const remaining=()=>items.filter(item=>!viewedIds(item).every(id=>acknowledged.has(id)));
  const destination=item=>{
    if(item.kind==='global' && item.agent_id)return JSON.stringify(['global',item.agent_id]);
    if(item.kind==='thread' && item.thread_id)return JSON.stringify(['thread',item.thread_id]);
    if(item.kind==='thread' && item.source?.id)return JSON.stringify(['thread',item.agent_id,item.source.type,item.source.project_id || item.project || null,item.source.id]);
    if(item.kind==='viewbox')return JSON.stringify(['viewbox',item.agent_id,item.viewbox_item_id]);
    if(item.kind==='signoff')return JSON.stringify(['signoff',item.signoff_id]);
    return item.id;
  };
  function distinctDestinations(rows){
    const groups=new Map();
    // The API orders newest first. Keep that destination's newest preview and
    // every underlying ID so dismissing its one tile clears the complete group.
    for(const item of rows){
      if(item.kind==='signoff' || item.kind==='reminder' || item.signoff_id || item.source?.type==='signoff')continue;
      const key=destination(item),previous=groups.get(key),ids=item.viewed_ids?.length?item.viewed_ids:[item.id];
      if(previous){
        previous.viewed_ids=[...new Set([...previous.viewed_ids,...ids])];
        // Legacy delivery and native chat share one DM: keep the newest preview, but reach the live conversation.
        if(item.kind==='global' && item.chat)previous.chat=true;
      }
      else groups.set(key,{...item,viewed_ids:[...ids]});
    }
    return [...groups.values()];
  }
  // Classify from operation metadata, never the editable title or Focus display name.
  const messageOperations=new Set(['telegram_send','telegram_send_file','agents_message_send']);
  const signoffPaths={
    message:'M21 11.5a8.5 8.5 0 0 1-8.5 8.5 9 9 0 0 1-4-.9L3 21l1.9-5.5a9 9 0 0 1-.9-4A8.5 8.5 0 0 1 12.5 3H13a8.5 8.5 0 0 1 8 8v.5Z',
    email:'M3 5h18v14H3zM3 5l9 7 9-7',
    approval:'M9 5H5v16h14V5h-4M9 3h6v4H9zM8 14l3 3 5-6',
    read:'M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12ZM12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6Z',
    request:'M12 20a8 8 0 1 0 0-16 8 8 0 0 0 0 16Z',
    // A rule an agent filed from the owner's words, for the owner to approve: the brain of Context's Learning section.
    rule:'M12 5a3 3 0 1 0-5.997.125 4 4 0 0 0-2.526 5.77 4 4 0 0 0 .556 6.588A4 4 0 1 0 12 18ZM12 5a3 3 0 1 1 5.997.125 4 4 0 0 1 2.526 5.77 4 4 0 0 1-.556 6.588A4 4 0 1 1 12 18ZM15 13a4.5 4.5 0 0 1-3-4 4.5 4.5 0 0 1-3 4M17.6 6.5a3 3 0 0 0 .4-1.375M6.003 5.125A3 3 0 0 0 6.401 6.5M3.477 10.896a4 4 0 0 1 .585-.396M19.938 10.5a4 4 0 0 1 .585.396M6 18a4 4 0 0 1-1.967-.516M19.967 17.484A4 4 0 0 1 18 18',
  };
  // Something to read and acknowledge: a queue row says so itself, a listed Signoff by its form.
  const toRead=s=>!!s.to_read || s.input?.kind==='acknowledge';
  // A question for the owner (an input request asking or requesting something): a queue row says so itself, a listed Signoff by its form.
  // ``asks`` names the kind on a queue row ('question' or 'request'; true from an older server means a question).
  const askKinds=['question','request','browser_action'];
  const askKind=s=>s.asks===true ? 'question' : askKinds.includes(s.asks) ? s.asks : askKinds.includes(s.input?.kind) ? s.input.kind : null;
  const asks=s=>!!askKind(s);
  // A timeline filing wears the Timeline view's own icon from the agent pane, the one the pane's navigation shows.
  const timelineIcon=()=>typeof T_VIEW_ICON==='object' ? (T_VIEW_ICON.timeline || '').replace('<svg ','<svg width="15" height="15" ') : '';
  // A browser action wears the browser icon the Chat tab card uses.
  const browserIcon=()=>typeof CHAT_VIEW_ICONS==='object' ? (CHAT_VIEW_ICONS.browser || '').replace('<svg ','<svg width="15" height="15" ') : '';
  const signoffIcon=s=>{
    if(s.operation_name==='timeline_file' && timelineIcon())return `<span class="attention-signoff" data-signoff-kind="filing" aria-hidden="true">${timelineIcon()}</span>`;
    if(!toRead(s) && askKind(s)==='browser_action' && browserIcon())return `<span class="attention-signoff" data-signoff-kind="browser" aria-hidden="true">${browserIcon()}</span>`;
    const kind=toRead(s) ? 'read' : asks(s) ? askKind(s) : s.operation_name==='experience_rule_check' ? 'rule' : (window.signoffMessageRenderer?.(s.operation_name)?.email || /^(account_email_|email_)(send|reply|forward)$/.test(s.operation_name || ''))
      || ['email.send','email.batch'].includes(s.platform?.submission?.tool) ? 'email'
      : (messageOperations.has(s.operation_name) || window.signoffMessageRenderer?.(s.operation_name)?.message) ? 'message' : 'approval';
    // A question is the font's own bold "?"; every other kind is a drawn icon.
    const mark=kind==='question' ? '<text x="12" y="20" text-anchor="middle" font-family="Inter, system-ui, sans-serif" font-size="22" font-weight="600" fill="currentColor" stroke="none">?</text>' : `<path d="${signoffPaths[kind]}"/>`;
    return `<span class="attention-signoff" data-signoff-kind="${kind}" aria-hidden="true"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round">${mark}</svg></span>`;
  };
  const icon=item=>item.kind==='signoff'
    ? signoffIcon(item)
    : item.kind==='viewbox' ? '<span class="attention-viewbox" aria-hidden="true"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M14 3H6v18h12V7zM14 3v5h4M9 12h6M9 16h6"/></svg></span>'
    : typeof identityAvatar==='function' ? identityAvatar('agent',item.agent_name,{agent_id:item.agent_id,...(typeof globalAgentProfile==='function'?globalAgentProfile(item.agent_id):null),...item.presentation}) : '<span aria-hidden="true">✉</span>';
  // A scheduled item says where its time stands, in this browser's zone: waiting, ran, or the yellow ending that needs
  // an acknowledgement. A waiting chip stays until the item runs or is cancelled; the others until acknowledged.
  const scheduledWhen=at=>{const when=new Date(at),now=new Date();if(Number.isNaN(when.getTime()))return String(at||'');
    const time=when.toLocaleTimeString([],{hour:'numeric',minute:'2-digit'});
    if(when.getFullYear()===now.getFullYear()&&when.getMonth()===now.getMonth()&&when.getDate()===now.getDate())return time;
    return when.toLocaleDateString([],{day:'numeric',month:'short'})+' · '+time;};
  // A scheduled item still to approve is a decision to make, not something waiting: it keeps its ordinary label and
  // gains the run time. Only an approved item is "waiting" (Scheduled, or Approved in advance when the owner said yes).
  const scheduledWords=schedule=>schedule.state!=='waiting'?(schedule.state==='ran'?'Ran, to read'
      :{failed:'Failed',not_confirmed:'Not confirmed',expired:'Not run',too_late:'Too late',conflicted:'Things changed'}[schedule.state]||'Finished')
    :schedule.needs_approval?null:(schedule.approved_by_policy?'Scheduled':'Approved in advance');
  const scheduledRuns=schedule=>schedule&&schedule.at?'runs '+scheduledWhen(schedule.at):'';
  const decisionWord=item=>toRead(item)?'Read':askKind(item)==='question'?'Question':askKind(item)==='request'?'Request':askKind(item)==='browser_action'?'Browser action':'Review';
  const pendingScheduleItem = item => !!(item.schedule && item.schedule.state==='waiting' && item.schedule.needs_approval);
  const scheduledLabel=item=>{const words=scheduledWords(item.schedule||{});
    return words?words+' · '+(item.schedule.at?scheduledWhen(item.schedule.at):'')+' · ':null;};
  const label=item=>item.kind==='signoff'?(item.schedule&&item.schedule.state
      ?(pendingScheduleItem(item)?decisionWord(item)+' · '+scheduledRuns(item.schedule)+' · ':(scheduledLabel(item)||''))
      :(toRead(item)?'Attention · ':askKind(item)==='question'?'Question · ':askKind(item)==='request'?'Request · ':askKind(item)==='browser_action'?'Browser · ':'Review · '))+item.title:item.agent_name+' · '+item.text;
  const button=item=>`<button type="button" class="attention-chip" data-attention-key="${esc(item.id)}"${item.yellow?' data-yellow="true"':''}${item.urgent?' data-urgent="true"':''} title="${esc(label(item))}\nRight-click to dismiss" aria-label="${esc(label(item))}">${icon(item)}<span class="attention-label">${esc(item.kind==='signoff'?(item.schedule&&item.schedule.state?(pendingScheduleItem(item)?decisionWord(item)+' · '+scheduledRuns(item.schedule):scheduledLabel(item).replace(/ · $/,'')+' · '+item.title):item.title):item.text)}</span></button>`;
  function paint(host){
    if(!host.isConnected){mounts.delete(host);return;}
    const current=remaining(),visible=current.slice(0,visibleLimit);
    host.innerHTML=`<div class="attention-stack">${visible.map(button).join('')}${current.length>visibleLimit?`<button type="button" class="attention-more" data-attention-more aria-label="Show all ${current.length} attention items">+${current.length-visibleLimit}</button>`:''}${!current.length?`<span class="attention-empty">${error?'Attention unavailable':loading?'Loading attention…':'Nothing new'}</span>`:''}</div>${error?'<button type="button" class="quiet attention-retry" data-attention-retry>Retry</button>':''}`;
  }
  const paintAll=()=>{mounts.forEach(paint);const current=remaining();lists.forEach(host=>{if(!host.isConnected){lists.delete(host);return;}host.innerHTML=current.length?current.map(button).join(''):'<p class="muted">Nothing new</p>';});paintSignoffs();};
  const unseen=item=>!viewedIds(item).every(id=>acknowledged.has(id));
  const signoffRows=id=>queueRows.filter(item=>item.signoff_id===id || item.source?.type==='signoff' && item.source.id===id);
  const signoffUnread=id=>pendingUnread.has(id) || signoffRows(id).some(unseen);
  const reminderKey=r=>`reminder:${r.reminder_id}:${r.occurrence_id}:${r.revision}`;
  const reminderUnread=r=>queueRows.some(item=>item.id===reminderKey(r) && unseen(item));
  function acceptQueue(data){queueRows=data.items || [];items=distinctDestinations(queueRows);discardedKeys=new Set(data.discarded || []);}
  const calendarIcon=()=>typeof T_VIEW_ICON==='object' ? T_VIEW_ICON.calendar || '' : '';
  const calendarVisible=()=>{const now=Date.now();return calendarRows.filter(row=>row.appear<=now && !(row.retire<=now) && !discardedKeys.has(row.key) && !pendingDiscards.has(row.key));};
  // The coordinator's timeline filings held for the owner's review: two or more collapse into one chip that opens them together.
  const isFiling=s=>s.operation_name==='timeline_file';
  // A pending Signoff that work is waiting on: its chip and its row carry a red frame.
  const signoffBlocking=s=>s?.state==='pending' && !!s.attention?.blocking;
  const filingsChip=()=>{const list=signoffs.filter(isFiling);return `<button type="button" class="focus-signoff-chip focus-filings-chip" data-filings-group aria-label="Filings to review · ${list.length}" title="Filings to review (${list.length})">${signoffIcon(list[0])}<span class="focus-filings-count">${list.length}</span></button>`;};
  // Each filing has its own Approve and Reject with an optional note to the coordinator; Approve all calls the ordinary approve
  // route once per filing still waiting, in order. Each failure is reported against its own card.
  function filingsOpen(){
    return window.focusExpansion.open({title:'Filings to review',mount(host){
      const box=document.createElement('div');box.className='filings-review';host.append(box);
      const cards=new Map(),renderer=window.signoffMessageRenderer?.('timeline_file');
      let busy=false,alive=true,summary='',loadError='';
      const preview=c=>renderer?.preview(c.s.preview);
      const approvable=c=>!!c.s && c.s.state==='pending' && !c.done && preview(c)?.ok===true;
      const actions=c=>approvable(c)?`<div class="filing-actions"><input type="text" class="filing-note" data-filing-note maxlength="2000" placeholder="${c.s.rejection_requires_message?'Reason (required to reject)':'Note to the coordinator (optional)'}" aria-label="Note to the coordinator" value="${esc(c.note||'')}"${busy?' disabled':''}><button type="button" class="sg-reject" data-filing-decide="reject"${busy?' disabled':''}>Reject</button><button type="button" class="sg-approve" data-filing-decide="approve"${busy?' disabled':''}>Approve</button></div>`:'';
      function paint(){
        if(!alive)return;
        const list=[...cards.values()],ready=list.filter(approvable).length;
        box.innerHTML=`<div class="filings-bar"><button type="button" class="sg-approve" data-filings-approve-all${busy||!ready?' disabled':''}>${busy?'Working…':`Approve all (${ready})`}</button></div>`
          +(loadError?`<p class="sg-notice" role="alert">${esc(loadError)}</p>`:'')+(summary?`<p class="sg-notice" role="status">${esc(summary)}</p>`:'')
          +list.map(c=>`<section class="filing-card" data-filing="${esc(c.id)}"><h3>${esc(c.s?.title||'Filing')}</h3>${c.s?preview(c)?.html||'':''}${actions(c)}${c.status?`<p class="filing-status" role="status">${esc(c.status)}</p>`:''}</section>`).join('');
      }
      // One decision through the ordinary route; the answer must be this filing, no longer pending.
      async function send(c,action,feedback){
        const s=c.s;
        const decided=coreData(await post('/root/signoffs/'+encodeURIComponent(c.id)+'/'+action,{proposal_revision:s.proposal_revision,payload_hash:s.payload_hash,expected_status_revision:s.status_revision,idempotency_key:newRequestId(),feedback}))?.signoff;
        if(!decided || decided.id!==c.id || decided.state==='pending')throw new Error('the decision could not be verified');
        c.done=true;
      }
      async function approveAll(){
        if(busy)return;busy=true;summary='';paint();
        let approved=0,failed=0;
        for(const c of cards.values()){
          if(!alive)break;
          if(!approvable(c))continue;
          try{await send(c,'approve',null);c.status='Approved';approved++;}
          catch(e){c.status='Not approved: '+(e?.message||'the request failed');failed++;}
          paint();
        }
        busy=false;summary=`${approved} approved${failed?`, ${failed} not approved`:''}.`;paint();void refreshSignoffs(false,['signoffs']);
      }
      async function decide(c,action){
        if(busy||!approvable(c))return;
        const note=(c.note||'').trim()||null,reject=action==='reject';
        if(reject && c.s.rejection_requires_message && !note){c.status='Add a reason to reject.';paint();return;}
        busy=true;summary='';c.status=reject?'Rejecting…':'Approving…';paint();
        try{await send(c,action,note);c.status=reject?'Rejected':'Approved';}
        catch(e){c.status=(reject?'Not rejected: ':'Not approved: ')+(e?.message||'the request failed');}
        busy=false;paint();void refreshSignoffs(false,['signoffs']);
      }
      const card=target=>cards.get(target.closest('[data-filing]')?.dataset?.filing);
      const click=event=>{
        if(event.target.closest('[data-filings-approve-all]')){void approveAll();return;}
        const button=event.target.closest('[data-filing-decide]'),c=button && card(button);
        if(c)void decide(c,button.dataset.filingDecide==='reject'?'reject':'approve');
      };
      // The note is kept on its card so a repaint (another card's decision) does not lose what was typed.
      const input=event=>{const field=event.target.closest?.('[data-filing-note]'),c=field && card(field);if(c)c.note=field.value;};
      box.addEventListener('click',click);box.addEventListener('input',input);
      (async()=>{
        const ids=signoffs.filter(isFiling).map(s=>s.id);
        for(const id of ids)cards.set(id,{id,s:null,status:'Loading…'});
        paint();
        await Promise.all(ids.map(async id=>{
          const c=cards.get(id);
          try{c.s=coreData(await api('/root/signoffs/'+encodeURIComponent(id))).signoff;c.status='';}
          catch(e){c.status='Could not load this filing: '+(e?.message||'the request failed');}
        }));
        if(!ids.length)loadError='No filings are waiting.';
        paint();
      })();
      return ()=>{alive=false;box.removeEventListener('click',click);box.removeEventListener('input',input);};
    }});
  }
  // Rows are updated in place: a chip keeps its element while its unread dot, label or title changes, so a repaint
  // landing between press and release (a reply refresh right after opening a thread) cannot turn the click into a miss.
  const CHIP_KEYS=['data-reminder-key','data-calendar-key','data-signoff-key'];
  const chipIdentity=el=>{
    for(const name of CHIP_KEYS)if(el.hasAttribute(name))return name+'='+el.getAttribute(name);
    return el.tagName+'|'+el.className+'|'+[...el.attributes].map(a=>a.name).filter(n=>n.startsWith('data-')).sort().join(',');
  };
  function patchChips(host,html){
    if(typeof document.createElement!=='function' || !host.children){host.innerHTML=html;return;} // a host without real elements
    const next=document.createElement('template');next.innerHTML=html;
    const old=new Map();
    for(const el of [...host.children]){const k=chipIdentity(el);if(old.has(k))el.remove();else old.set(k,el);}
    const wanted=[...next.content.children].map(fresh=>{
      const el=old.get(chipIdentity(fresh));
      if(!el)return fresh;
      old.delete(chipIdentity(fresh));
      for(const a of [...el.attributes])if(!fresh.hasAttribute(a.name))el.removeAttribute(a.name);
      for(const a of [...fresh.attributes])if(el.getAttribute(a.name)!==a.value)el.setAttribute(a.name,a.value);
      if(el.innerHTML!==fresh.innerHTML)el.innerHTML=fresh.innerHTML;
      return el;
    });
    for(const el of old.values())el.remove();
    // Only chips out of place move; a kept chip in its place is never detached.
    wanted.forEach((el,i)=>{if(host.children[i]!==el)host.insertBefore(el,host.children[i] || null);});
    for(const node of [...host.childNodes])if(node.nodeType!==1)node.remove();
  }
  function paintSignoffs(){
    for(const [host,mount] of signoffMounts){
      if(!host.isConnected){signoffMounts.delete(host);continue;}
      // Due reminders lead, oldest first; calendar events sit at the right end of the row, oldest first, each staying until two hours
      // after its end or a discard.
      const now=Date.now();
      const bells=dueReminders.map(r=>{const unread=reminderUnread(r);return {at:Date.parse(r.due_at || r.at) || 0,html:`<button type="button" class="focus-signoff-chip focus-reminder-chip" data-reminder-key="${esc(r.reminder_id)}" data-reminder-state="due" data-unread="${unread}" aria-label="${esc('Reminder due: '+r.text)}${unread?' · Unread':''}" title="${esc(r.text)}">${reminderIcon}</button>`};});
      const events=calendarVisible().map(row=>({at:row.appear,html:`<button type="button" class="focus-signoff-chip focus-calendar-chip" data-calendar-key="${esc(row.key)}" data-calendar-state="${row.appear+(row.event.start.length===10?0:3600000)<=now?'past':'upcoming'}" aria-label="${esc('Calendar: '+row.label)}" title="${esc(row.label+'\nRight-click to discard')}">${calendarIcon()}</button>`}));
      const due=bells.sort((a,b)=>a.at-b.at).map(item=>item.html).join(''),agenda=events.sort((a,b)=>a.at-b.at).map(item=>item.html).join('');
      const recovery=recoveryCount ? '<button type="button" class="quiet" data-reminder-recovery>Unconfirmed reminder changes</button>' : recoveryError ? '<button type="button" class="quiet" data-reminder-recovery-check>Retry reminder session</button>' : '';
      const grouped=signoffs.filter(isFiling).length>1;
      // A scheduled item keeps its chip while it waits, and until the owner acknowledges that it ran or ended yellow.
      // The owner's queue already applies that rule and its ids carry the stage, so the chip is read from those rows at
      // every paint (the queue read and the signoff read finish in either order).
      const scheduledChips=queueRows.filter(item=>item.kind==='signoff' && item.signoff_id && item.schedule && item.schedule.state)
        .filter(item=>!signoffs.some(row=>row.id===item.signoff_id))
        .map(item=>({...item,id:item.signoff_id,scheduleKey:item.id}));
      scheduledStrip=scheduledChips;
      const strip=[...signoffs,...scheduledStrip];
      const chipText=s=>{const schedule=s.schedule||{};
        if(schedule.state&&schedule.needs_approval)return decisionWord(s)+' · '+scheduledRuns(schedule);
        return schedule.state?scheduledWords(schedule)+(schedule.at?' · '+scheduledWhen(schedule.at):''):(mount.name?.(s.id)||s.title);};
      const markup=due+recovery+(grouped?filingsChip():'')+[...strip.filter(s=>!toRead(s) && !(grouped && isFiling(s))),...strip.filter(toRead)].map(s=>{const title=mount.name?.(s.id)||s.title,schedule=s.schedule||{},unread=schedule.state?false:signoffUnread(s.id);const blocking=signoffBlocking(s);
        const words=schedule.state?scheduledWords(schedule):'',when=schedule.at?scheduledWhen(schedule.at):'';
        const aria=schedule.needs_approval?`${decisionWord(s)} ${title} · ${scheduledRuns(schedule)}${s.urgent?' · Urgent':''}`
          :schedule.state?`${words}${when?' at '+when:''}: ${title}${s.urgent?' · Urgent':''}`
          :`${decisionWord(s)} ${title}${blocking?' · Blocking':''}${unread?' · Unread':''}`;
        const hint=schedule.needs_approval?'Decide it, or change its time'
          :schedule.state?(schedule.state==='waiting'?'Stays until it runs or is cancelled':'Right-click to acknowledge')
          :`Right-click to mark ${unread?'read':'unread'}`;
        return `<button type="button" class="focus-signoff-chip" data-signoff-key="${esc(s.id)}" data-unread="${unread}"${signoffScheduleKey(s)}${schedule.state?' data-schedule="true"':''}${blocking?' data-blocking="true"':''}${s.yellow?' data-yellow="true"':''}${s.urgent?' data-urgent="true"':''} aria-label="${esc(aria)}" title="${esc(schedule.state?(s.title||title):title)}\n${esc(chipText(s))}${s.urgent?' (urgent)':''}\n${esc(hint)}">${signoffIcon(s)}<span class="attention-label">${esc(chipText(s))}</span></button>`;}).join('')+agenda;
      const html=markup+(signoffsError?'<button type="button" class="quiet" data-signoffs-retry>Retry signoffs</button>':'')+(remindersError?'<button type="button" class="quiet" data-reminders-retry>Retry reminders</button>':'')+(calendarError?'<button type="button" class="quiet" data-calendar-retry title="'+esc(calendarError)+'">Retry calendar</button>':'');
      if(host._signoffHTML!==html){
        const focused=document.activeElement, key=host.contains?.(focused) && focused?.matches?.('[data-signoff-key],[data-reminder-key]') ? chipKey(focused) : null;
        patchChips(host,html);host._signoffHTML=html;
        if(key)[...host.querySelectorAll('[data-signoff-key],[data-reminder-key]')].find(chip=>chipKey(chip)===key)?.focus({preventScroll:true});
      }
      host.hidden=!markup && !signoffsError && !remindersError && !calendarError;
    }
    notifyCalendar();
    paintSelection();
  }
  async function loadSignoffs(){
    signoffsLoading=true;
    try{
      const rows=[],seen=new Set();let cursor=null;
      do{
        const query=new URLSearchParams({states:'pending',limit:'50'});if(cursor)query.set('cursor',cursor);
        const data=coreData(await api('/root/signoffs?'+query));
        if(!Array.isArray(data.items))throw new Error('Invalid signoff list');
        rows.push(...data.items);cursor=data.next_cursor;
        if(cursor && seen.has(cursor))throw new Error('Repeated signoff page');
        seen.add(cursor);
      }while(cursor);
      const pending=[...new Map(rows.filter(s=>s.state==='pending' && !resolved.has(occurrenceKey({kind:'signoff',id:s.id,item:s}))).map(s=>[s.id,s])).values()];
      signoffs=pending;signoffsError='';sources.signoffs.okAt=Date.now();
    }catch(e){signoffsError=e.message;if(accessLost(e)){signoffs=[];sources.signoffs.okAt=0;}}
    finally{signoffsLoading=false;paintSignoffs();}
  }
  // A failed or denied reminder read keeps the last list; losing access hides reminders entirely.
  async function loadReminders(){
    try{dueReminders=(await remindersOwnerDue()).filter(item=>!resolved.has(occurrenceKey({kind:'reminder',id:item.reminder_id,item})));remindersError='';sources.reminders.okAt=Date.now();}
    catch(e){
      if(accessLost(e)){dueReminders=[];remindersError='';}
      else remindersError=e.message||'Reminders unavailable';
    }
  }
  // The browser reads the owner's calendars itself. A failed read keeps the last events; losing access removes them.
  async function loadCalendar(){
    if(typeof calendarQueueLoad!=='function')return;
    try{const data=await calendarQueueLoad();calendarRows=data.items;calendarCalendars=data.calendars;calendarError=data.errors.join(' · ');calendarLoaded=true;sources.calendar.okAt=Date.now();}
    catch(e){
      if(accessLost(e)){calendarRows=[];calendarCalendars=[];calendarError='';}
      else calendarError=e.message || 'Calendar unavailable';
    }
  }
  // Three sources (Signoffs, due reminders, calendar), each with one read in flight and one trailing read, each painting as soon as
  // its own read ends: a slow calendar provider never holds back a Signoff chip or a reminder. A trigger names the sources it is about.
  // `ordinary` is a mount: it reuses an in-flight read or a recent success (no error, under 60 s) and never records a trailing read.
  // A hidden tab reads nothing here (nothing outside the page depends on the strip or the queue); the focus and visibility
  // trigger below reads once when the tab is back, which also starts each source's timer again.
  // Each source has its own 60 s timer, cleared before it is set again, so there is never more than one per source.
  const sources={signoffs:{load:loadSignoffs,fresh:()=>!signoffsError},reminders:{load:()=>typeof remindersOwnerDue==='function'?loadReminders():null,fresh:()=>!remindersError},
    calendar:{load:loadCalendar,fresh:()=>!calendarError}};
  for(const source of Object.values(sources)){source.okAt=0;source.promise=null;source.again=false;source.timer=undefined;}
  const sourceNames=Object.keys(sources);
  function armSource(source,ms=60000){clearTimeout(source.timer);source.timer=setTimeout(()=>{void (source.promise||readSource(source));},ms);}
  function readSource(source,ordinary=false){
    if(document.hidden)return Promise.resolve();
    if(!ordinary)source.okAt=0;
    if(!signoffMounts.size)return Promise.resolve();
    if(ordinary && source.promise)return source.promise;
    if(ordinary && source.fresh() && Date.now()-source.okAt<60000){armSource(source,60000-(Date.now()-source.okAt));return Promise.resolve();}
    if(source.promise){source.again=true;return source.promise;}
    source.promise=(async()=>{
      try{do{source.again=false;await source.load();paintSignoffs();}while(source.again && signoffMounts.size);}
      finally{source.promise=null;clearTimeout(source.timer);if(signoffMounts.size)armSource(source);}
    })();
    return source.promise;
  }
  function refreshSignoffs(ordinary=false,names=sourceNames){
    return Promise.all(names.map(name=>readSource(sources[name],ordinary))).then(()=>{});
  }
  // Right-click on a Signoff chip toggles it read/unread. Read clears every new row about it (its own and replies on it);
  // unread forgets the current version's viewed marker so the server lists it as new again. Neither decides the Signoff.
  function signoffContextMenu(event){
    const chip=event.target.closest('[data-signoff-key]');if(!chip || !event.currentTarget.contains(chip))return;
    const s=signoffs.find(item=>item.id===chip.dataset.signoffKey)||scheduledStrip.find(item=>item.id===chip.dataset.signoffKey);if(!s)return;
    event.preventDefault();
    if(s.schedule){void acknowledgeScheduled(s);return;}
    if(signoffUnread(s.id)){
      if(pendingUnread.delete(s.id))paintSignoffs();
      void acknowledge([`signoff:${s.id}:${s.proposal_revision}:${s.payload_hash}`,...signoffRows(s.id).flatMap(viewedIds)]);
      return;
    }
    const key=`signoff:${s.id}:${s.proposal_revision}:${s.payload_hash}`;
    acknowledged.delete(key);pendingUnread.add(s.id);paintSignoffs();
    const settle=()=>pendingUnread.delete(s.id);
    void persist({unviewed:[key]},settle,settle,'Could not mark unread');
  }
  // The per-stage key the owner's queue uses; the server ignores it for a waiting item, which stays.
  function acknowledgeScheduled(signoff){
    if(!signoff.scheduleKey || signoff.schedule?.state==='waiting')return Promise.resolve();
    return persist({viewed:[signoff.scheduleKey]},()=>{},()=>{signoffs=signoffs.filter(row=>row!==signoff);paintSignoffs();},'Could not acknowledge it');
  }
  // The Signoff panel's own Acknowledge button calls this, so its chip leaves the row at once.
  window.sgAttentionAcknowledged = id => {signoffs=signoffs.filter(row=>row.id!==id);
    scheduledStrip=scheduledStrip.filter(row=>row.id!==id);
    // The queue rows keep the strip's scheduled chips; drop the one just acknowledged so it leaves at once.
    queueRows=queueRows.filter(row=>row.signoff_id!==id);paintSignoffs();};
  function reminderContextMenu(event){
    const calendar=event.target.closest('[data-calendar-key]');
    if(calendar && event.currentTarget.contains(calendar)){event.preventDefault();void discardCalendar(calendar.dataset.calendarKey);return;}
    const chip=event.target.closest('[data-reminder-key]'); if(!chip || !event.currentTarget.contains(chip)){signoffContextMenu(event);return;}
    event.preventDefault();
    const reminder=dueReminders.find(r=>r.reminder_id===chip.dataset.reminderKey);
    if(reminder)void remindersDismissDue(reminder).catch(error=>toast(error.message || 'Could not dismiss reminder.'));
  }
  // A strip event opens as a Signoff card; saving its status or "Got it" takes its chip off the strip.
  const openCalendarRow=(row,origin)=>Promise.resolve(calendarOpen(row.event,calendarCalendars,()=>{},row.event,origin,{card:true,onDone:()=>discardCalendar(row.key)}));
  // Each event pops up once per page session when its chip first shows; events already over at page load stay quiet.
  const calendarNotified=new Set();let calendarNotifyStarted=false;
  function notifyCalendar(){
    try{
      if(typeof notify!=='function' || typeof calendarToastLine!=='function' || (typeof embeddedAgentPane!=='undefined' && embeddedAgentPane))return;
      if(!calendarLoaded || !queueOkAt)return;
      const now=Date.now(),first=!calendarNotifyStarted;calendarNotifyStarted=true;
      for(const row of calendarVisible()){
        if(calendarNotified.has(row.key))continue;
        calendarNotified.add(row.key);
        if(first && calendarEventSpan(row.event).end<=now)continue;
        notify({text:row.event.title||'Event',sub:calendarToastLine(row.event,now),icon:typeof T_VIEW_ICON==='object'?T_VIEW_ICON.calendar:undefined,
          onClick:()=>openCalendarRow(row,document.activeElement),
          actions:[{label:'Open',run:()=>openCalendarRow(row,document.activeElement)},{label:'Got it',run:()=>discardCalendar(row.key)}]});
      }
    }catch(e){console.error(e);}
  }
  function signoffClick(event){
    if(event.target.closest('[data-reminder-recovery-check]')){void refreshReminderRecovery();return;}
    if(event.target.closest('[data-reminder-recovery]')){void remindersOpenUnconfirmed();return;}
    if(event.target.closest('[data-signoffs-retry],[data-reminders-retry],[data-calendar-retry]')){void refreshSignoffs();return;}
    const calendarChip=event.target.closest('[data-calendar-key]');
    if(calendarChip){
      const row=calendarRows.find(item=>item.key===calendarChip.dataset.calendarKey);
      // Provider writes made from the event dialog reach the strip through the calendar change listener.
      if(row)void openCalendarRow(row,calendarChip).catch(e=>toast(e.message));
      return;
    }
    if(event.target.closest('[data-filings-group]')){void filingsOpen().catch(e=>toast(e.message));return;}
    const chip=event.target.closest('[data-reminder-key],[data-signoff-key]');
    const entry=chip && entries().find(item=>entryKey(item)===chipKey(chip));
    if(entry)void selectEntry(entry,event.currentTarget);
  }

  async function loadQueue(){
    loading=true;const request=++generation;
    try{const data=coreData(await api('/root/attention-queue'));if(request===generation){acceptQueue(data);error='';queueOkAt=Date.now();}}
    catch(e){if(request===generation){error=e.message;if(accessLost(e)){acceptQueue({});queueOkAt=0;}}}
    finally{loading=false;paintAll();notifyCalendar();}
  }
  // One read at a time. Explicit triggers (focus, reply change, retry) arriving in flight
  // record a single trailing read and resolve after it; the poll timer never does.
  // `ordinary` is a mount: it reuses an in-flight read or a recent success and never records a trailing read.
  function refresh(ordinary=false){
    if(ordinary && !saving){
      if(loadPromise)return loadPromise;
      if(!error && Date.now()-queueOkAt<10000){
        clearTimeout(timer);timer=setTimeout(()=>{void (loadPromise||refresh());},10000-(Date.now()-queueOkAt));
        return Promise.resolve();
      }
    }
    // During a save the caller gets the write chain: the deferred read starts after it settles and is not awaited.
    if(saving){refreshAfterSave=true;return writes;}
    if(document.hidden)return Promise.resolve();
    if(loadPromise){loadAgain=true;return loadPromise;}
    loadPromise=(async()=>{
      try{
        do{loadAgain=false;await loadQueue();}while(loadAgain && !saving && (mounts.size || signoffMounts.size));
        if(loadAgain && saving)refreshAfterSave=true;
      }finally{loadPromise=null;clearTimeout(timer);if(mounts.size || signoffMounts.size)timer=setTimeout(()=>{void (loadPromise||refresh());},10000);}
    })();
    return loadPromise;
  }
  // Serialize additive preference writes. An older poll cannot restore a dismissed
  // item, and one completed dismissal cannot be discarded by another in flight.
  function persist(change,rollback,done,failure){
    saving++;generation++;
    const saved=writes.then(async()=>{
      const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),15000);
      try{
        const data=coreData(await post('/root/attention-queue',change,{signal:controller.signal}));
        acceptQueue(data);error='';queueOkAt=Date.now();done?.();paintAll();
      }catch(e){rollback();paintAll();toast(failure+': '+(e.name==='AbortError'?'Save timed out. Right-click again to retry.':e.message));}
      finally{
        clearTimeout(timeout);
        saving--;
        if(!saving && refreshAfterSave){refreshAfterSave=false;void refresh();}
      }
    });
    writes=saved.catch(()=>{});return saved;
  }
  function acknowledge(ids){
    const keys=[...new Set(ids || [])].filter(id=>!acknowledged.has(id));
    if(!keys.length)return Promise.resolve();
    keys.forEach(id=>acknowledged.add(id));
    // Clear every mounted copy immediately; keep the source rows for rollback on failure.
    paintAll();
    return persist({viewed:keys},()=>keys.forEach(id=>acknowledged.delete(id)),null,'Could not clear attention');
  }
  // Right-click on a calendar chip: gone at once, kept off the strip by the server, never touching the provider event.
  function discardCalendar(key){
    if(!key || pendingDiscards.has(key) || discardedKeys.has(key))return Promise.resolve();
    pendingDiscards.add(key);paintAll();
    return persist({discarded:[key]},()=>pendingDiscards.delete(key),()=>pendingDiscards.delete(key),'Could not discard calendar event');
  }
  function signoffViewed(s,element){
    if(document.hidden)return;
    if(element && (!element.isConnected || !element.getClientRects().length || element.closest('[hidden],[inert],[aria-hidden="true"]') || getComputedStyle(element).visibility==='hidden'))return;
    const key=`signoff:${s.id}:${s.proposal_revision}:${s.payload_hash}`;
    void acknowledge([key]);
  }
  function reminderViewed(r){
    if(document.hidden || r.state!=='due' || !r.occurrence_id)return;
    void acknowledge([reminderKey(r)]);
  }
  function viewboxViewed(item){
    const key=item.attention_id;
    if(document.hidden || !key)return;
    void acknowledge([key]);
  }
  async function open(item){
    if(item.kind==='viewbox'){await agviewboxNavigate(item);return;}
    if(item.kind!=='signoff'){
      // Native/private read cursors clear the queue only after the conversation actually loads.
      // Legacy Telegram/capture entries have no read cursor: show their exact text before clearing.
      if(item.kind==='global' && !item.chat){
        await window.focusExpansion.open({title:item.agent_name,agentId:item.agent_id,mount(host,session){
          const message=document.createElement('p');message.className='attention-message';message.textContent=item.body || item.text || '';
          const button=document.createElement('button');button.type='button';button.className='quiet';button.textContent='Open chat';
          button.onclick=()=>void replyNotifications.open(item);
          host.append(message,button);void acknowledge(item.viewed_ids);
          return ()=>{button.onclick=null;};
        }});
      }else{
        const chat=item.chat && document.querySelector(`[data-global-chat="${CSS.escape(item.agent_id)}"]`);
        if(chat?.getClientRects().length && !chat.closest('[hidden],[inert],[aria-hidden="true"]') && getComputedStyle(chat).visibility!=='hidden'){
          chat.querySelector('.gchat-jump')?.click();
          chat.querySelector('.gchat-composer textarea')?.focus({preventScroll:true});return;
        }
        await replyNotifications.open(item);
      }
      return;
    }
    await sgFocusOpen('Signoff', {workspace:()=>item.project || 'scope:global',
      global:item.globalReview || !item.project_id,category:item.category,item:()=>({id:item.signoff_id,projectId:item.project_id}),
      waitingOnly:false,execution:true,...(item.proposal_revision != null && item.payload_hash ? {expectedBinding:{signoff_id:item.signoff_id,proposal_revision:item.proposal_revision,payload_hash:item.payload_hash,actionable:item.actionable !== false}} : {})}, () => { void refreshSignoffs(false,['signoffs']); });
  }
  function dismiss(event){
    const target=event.target.closest('[data-attention-key]');
    const item=target && items.find(row=>row.id===target.dataset.attentionKey);
    if(!item)return;
    event.preventDefault();event.stopPropagation();
    void acknowledge(viewedIds(item));
  }
  function clicks(event){
    const target=event.target.closest('button');if(!target)return;
    if(target.hasAttribute('data-attention-retry')){void refresh();return;}
    if(target.hasAttribute('data-attention-more')){
      void window.focusExpansion.open({title:'New attention',mount(host){
        host.classList.add('attention-all');host.innerHTML=remaining().map(button).join('');
        lists.add(host);host.addEventListener('click',clicks);host.addEventListener('contextmenu',dismiss);
        return ()=>{lists.delete(host);host.removeEventListener('click',clicks);host.removeEventListener('contextmenu',dismiss);};
      }});return;
    }
    const item=items.find(row=>row.id===target.dataset.attentionKey);
    if(item){
      void open(item).catch(e=>toast(e.message));
    }
  }
  document.addEventListener('reminder-attempts-changed',()=>{if(signoffMounts.size)void refreshReminderRecovery();});
  document.addEventListener('reply-notifications-changed',()=>{if(signoffMounts.size)paintSignoffs();if(mounts.size || signoffMounts.size)void refresh();});
  if(typeof onTabBack==='function')onTabBack(()=>{if(mounts.size || signoffMounts.size)void refresh();void refreshSignoffs();if(signoffMounts.size)void refreshReminderRecovery();});
  if(typeof onChange==='function')onChange(['signoffs'],null,()=>{void refreshSignoffs(false,['signoffs']);if(mounts.size || signoffMounts.size)void refresh();});
  // signoffIcon: Chat's Signoff rows (signoffs.js sgChatMount) wear the same icon as the chips here.
  return {discardCalendar,signoffViewed,signoffIcon,reminderViewed,viewboxViewed,refresh,refreshSignoffs,paintSignoffs,
    mountSignoffs(host,name,opener){const calendarListener=()=>void refreshSignoffs(false,['calendar']);if(typeof calendarChanges!=='undefined')calendarChanges.add(calendarListener);signoffMounts.set(host,{name,opener,calendarListener});host.addEventListener('click',signoffClick);host.addEventListener('contextmenu',reminderContextMenu);paintSignoffs();void refreshSignoffs(true);void refresh(true);void refreshReminderRecovery();
      return ()=>{if(typeof calendarChanges!=='undefined')calendarChanges.delete(calendarListener);if(selected?.host===host)clearSelection(selected);signoffMounts.delete(host);host.removeEventListener('click',signoffClick);host.removeEventListener('contextmenu',reminderContextMenu);delete host._signoffHTML;if(!signoffMounts.size){for(const source of Object.values(sources))clearTimeout(source.timer);if(!mounts.size)clearTimeout(timer);}};},
    mount(host){mounts.add(host);host.addEventListener('click',clicks);host.addEventListener('contextmenu',dismiss);paint(host);void refresh(true);
    return ()=>{mounts.delete(host);host.removeEventListener('click',clicks);host.removeEventListener('contextmenu',dismiss);if(!mounts.size && !signoffMounts.size)clearTimeout(timer);};}};
})();
