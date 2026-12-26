// Shared owner queue. Message read cursors and Signoff decisions remain independent.
const attentionQueue=(()=>{
  const visibleLimit=6;
  let items=[],loading=false,error='',timer,loadPromise=null,loadAgain=false,generation=0,saving=0,refreshAfterSave=false,writes=Promise.resolve();
  let queueRows=[];
  // Calendar events no longer have chips: the Calendar launcher wears a yellow dot in the 30 minutes before a timed event starts
  // (repainted every minute). The rows still feed the pop-ups, which keep the one-hour lead, the two-hour tail and the owner's discards.
  let calendarRows=[],calendarCalendars=[],calendarError='',calendarLoaded=false,discardedKeys=new Set();
  const pendingDiscards=new Set();
  const mounts=new Set(),lists=new Set(),acknowledged=new Set(),signoffMounts=new Map();
  // Signoffs the owner just marked unread from the strip, shown unread until the server answers.
  const pendingUnread=new Set();
  let queueOkAt=0;
  let signoffs=[],signoffsError='';
  // The pending rows of the last good list read are kept in the browser's storage (only what the chips draw), and drawn again, dimmed and
  // not clickable, when the page opens, until the first real read replaces them. Every storage access can fail and then changes nothing.
  const rememberedKey='qorqbot-signoffs-remembered:'+(typeof location!=='undefined'?location.origin:'');
  const rememberedFields=s=>({id:s.id,title:s.title,state:s.state,operation_name:s.operation_name,category:s.category,to_read:s.to_read,asks:s.asks,
    request_key:s.request_key,input:s.input?.kind?{kind:s.input.kind}:undefined,platform:s.platform?.submission?.tool?{submission:{tool:s.platform.submission.tool}}:undefined,
    proposal_revision:s.proposal_revision,payload_hash:s.payload_hash,status_revision:s.status_revision,review_project_id:s.review_project_id,created_at:s.created_at,
    attention:{blocking:!!s.attention?.blocking,snoozed_until:s.attention?.snoozed_until}});
  let rememberedText='';
  function readRemembered(){
    try{
      const data=JSON.parse(localStorage.getItem(rememberedKey)||'null');
      return Array.isArray(data?.rows)?data.rows.filter(row=>row && typeof row.id==='string' && row.state==='pending').slice(0,100):[];
    }catch(_){return [];}
  }
  function writeRemembered(){
    try{
      const text=JSON.stringify({rows:signoffs.map(rememberedFields)});
      if(text!==rememberedText){localStorage.setItem(rememberedKey,text);rememberedText=text;}
    }catch(_){/* Nothing is kept this time. */}
  }
  signoffs=readRemembered();
  // True while the strip still shows the remembered rows: the first list read that works (or a lost access) ends it.
  let signoffsRemembered=signoffs.length>0;
  // Due reminders addressed to the owner. Opening or reading one never changes it; only an explicit dismiss/snooze/cancel does.
  let dueReminders=[],remindersError='',recoveryCount=0,recoveryGeneration=0;
  async function refreshReminderRecovery(){
    const request=++recoveryGeneration; recoveryCount=0; paintSignoffs();
    try { const owner=await remVerifiedOwner(); if(request===recoveryGeneration) recoveryCount=[...remAttempts.values()].filter(a=>a.owner===owner).length; }
    catch (_) { /* The next change counts them again. */ }
    if(request===recoveryGeneration)paintSignoffs();
  }
  let selected = null;
  const resolved = new Set();
  // A decision leaves at once; if the server then refuses it the chip comes back where it was, marked "Not saved". `left` keeps what
  // finishEntry took off the strip, `notSaved` the ids whose decision was refused.
  const left = new Map(), notSaved = new Set();
  const entryKey = entry => `${entry.kind}:${entry.id}`;
  const failed = (error, at) => say(error?.message || 'This could not be opened.', {at, error: true});
  const occurrenceKey = entry => entry.kind === 'signoff'
    ? `${entryKey(entry)}:${entry.item.proposal_revision}:${entry.item.payload_hash}`
    : `${entryKey(entry)}:${entry.item.occurrence_id}`;
  // A mounted queue may show only some Signoffs (the record-list tab shows those of its own records); the Focus row
  // mounts no filter. The filter is read at paint and at every list lookup, so a filter that throws hides, never breaks.
  const mountedFilter = host => signoffMounts.get(host)?.filter || null;
  // A snoozed Signoff is off the strip and its lists until its time; the repaint each minute brings it back.
  const snoozed = item => Date.parse(item.attention?.snoozed_until || '') > Date.now();
  const shownSignoffs = host => {
    const filter = mountedFilter(host), awake = signoffs.filter(item => !snoozed(item));
    if (!filter) return awake;
    return awake.filter(item => { try { return !!filter(item); } catch (_) { return false; } });
  };
  const entries = (host) => {
    const shown = shownSignoffs(host);
    return [
      // A filtered queue shows no reminder chip, so stepping never opens one from it.
      ...(!mountedFilter(host) ? [...dueReminders].sort((a,b)=>(Date.parse(a.due_at || a.at)||0)-(Date.parse(b.due_at || b.at)||0))
        .map(item=>({kind:'reminder',id:item.reminder_id,item})) : []),
      ...[...shown.filter(s=>!toRead(s)),...shown.filter(toRead)]
        .map(item=>({kind:'signoff',id:item.id,item})),
    ];
  };
  const CHIP_SELECTOR = '[data-signoff-key],[data-reminder-group],[data-signoff-group]';
  const chipKey = chip => chip.dataset.reminderGroup ? 'group:reminders' : chip.dataset.signoffGroup ? `group:${chip.dataset.signoffGroup}` : `signoff:${chip.dataset.signoffKey}`;
  // A queue chip is current while its list, or an item opened from it, is open.
  const chipCurrent = (chip,host) => {
    if (selected?.host !== host) return false;
    const group = chip.dataset.reminderGroup ? 'reminders' : chip.dataset.signoffGroup;
    if (!group) return selected.key === chipKey(chip);
    if (selected.kind === 'list') return selected.group === group;
    return group === 'reminders' ? selected.entry.kind === 'reminder' : selected.entry.kind === 'signoff' && signoffKind(selected.entry.item) === group;
  };
  function paintSelection() {
    for (const host of signoffMounts.keys()) for (const chip of host.querySelectorAll?.(CHIP_SELECTOR) || []) {
      if (chipCurrent(chip,host)) chip.setAttribute('aria-current','true');
      else chip.removeAttribute('aria-current');
    }
  }
  function clearSelection(session) {
    if (selected !== session) return;
    selected = null; paintSelection();
  }
  // The entry that opens after `order[index]` is decided: the next still-pending one that is not a queue kind, wrapping round. `without`
  // leaves one entry (the one still open) out of the choice.
  function stepTo(order,index,without,host) {
    const pending = entries(host).filter(entry=>entryKey(entry)!==without && (entry.kind!=='signoff' || !groupKinds.includes(signoffKind(entry.item)))), candidates = [...order.slice(index+1),...order.slice(0,index)];
    return candidates.map(key=>pending.find(entry=>entryKey(entry)===key)).find(Boolean) || pending[0];
  }
  async function finishEntry(session,snoozedUntil) {
    if (session.resolved) return;
    session.resolved = true;
    const before = entries(session.host), order = before.some(entry=>entryKey(entry)===session.key) ? before.map(entryKey) : session.order;
    const index = order.indexOf(session.key), kind = session.entry.kind === 'signoff' ? signoffKind(session.entry.item) : null;
    // Put off, not decided: it stays in the list and shows again at its time.
    if (snoozedUntil) signoffs = signoffs.map(item=>item.id===session.entry.id?{...item,attention:{...item.attention,snoozed_until:snoozedUntil}}:item);
    else resolved.add(occurrenceKey(session.entry));
    if (session.entry.kind === 'signoff' && !snoozedUntil) {
      const at = signoffs.findIndex(item=>item.id===session.entry.id);
      if (at >= 0) { left.set(session.entry.id,{item:signoffs[at],index:at}); if (left.size > 100) left.delete(left.keys().next().value); }
      notSaved.delete(session.entry.id);
    }
    dueReminders = dueReminders.filter(item=>!resolved.has(occurrenceKey({kind:'reminder',id:item.reminder_id,item})));
    signoffs = signoffs.filter(item=>!resolved.has(occurrenceKey({kind:'signoff',id:item.id,item})));
    paintSignoffs();
    await session.opening;
    // A late completion never takes over another selection, a closed surface, or a hidden tab.
    if (selected === session && session.host.isConnected && session.handle?.isCurrent?.() && !document.hidden) {
      await session.handle.close();
      if (!session.handle.isCurrent() && (!selected || selected === session)) {
        clearSelection(session);
        // The next one of the same kind opens (the most recent one older than the one just closed, else the newest left, with its
        // back button to the list); with none left, Focus and its notes show. Singles step among themselves.
        if (session.entry.kind === 'reminder') {
          const item = newestNext(listItems('reminders', session.host), session.entry.item, dueTime);
          if (item) await selectEntry(listEntry('reminders',item),session.host,'reminders');
        } else if (groupKinds.includes(kind)) {
          const item = newestNext(groupList(kind, session.host), session.entry.item, createdTime);
          if (item) await selectEntry(listEntry(kind,item),session.host,kind);
        } else {
        const next = stepTo(order,index,undefined,session.host);
        if (next) await selectEntry(next,session.host);
        }
      }
    }
    // A reminder resolves with no Signoff change event behind it, so its sources are read again here, as they always were.
    if (session.entry.kind === 'reminder') { void refreshSignoffs(false,['reminders']); void refresh(); }
  }
  // Once a card has painted and the browser is idle, the Signoff that would open next is read into the cache (js/signoffs.js sgPrefetch), so
  // opening it paints at once. A queue kind reads the next one of its own kind.
  const whenIdle = fn => typeof requestIdleCallback==='function' ? requestIdleCallback(fn) : setTimeout(fn,0);
  function readAhead(session) {
    if (session.readAhead || session.resolved || typeof sgPrefetch!=='function') return;
    session.readAhead = true;
    whenIdle(()=>{
      if (selected!==session || session.resolved || session.entry.kind!=='signoff') return;
      const kind = signoffKind(session.entry.item);
      const next = groupKinds.includes(kind) ? (item=>item&&{kind:'signoff',id:item.id,item})(newestNext(groupList(kind, session.host), session.entry.item, createdTime)) : stepTo(session.order,session.order.indexOf(session.key),session.key,session.host);
      if (next?.kind==='signoff') sgPrefetch('scope:global',next.id,next.item.review_project_id??null);
    });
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
  // The list behind a queue chip: a Focus surface with one row per pending Signoff of the kind, oldest first, repainted by paintSignoffs.
  // The word beside a chip's icon while the strip has room for it (fitChips): the kind it stands for, or that an answer was not saved.
  const chipWord=(word,unsaved=false)=>`<span class="focus-chip-word">${esc(unsaved?'Not saved':word)}</span>`;
  const groupOne={approval:'Signoff',request:'Request',rule:'Rule',browser:'Browser action',message:'Message',email:'Email',learning:'Learning',read:'To read',question:'Question',session:'Session',reminders:'Reminder'};
  // Compact ages for the list rows: Just now, 5m ago, 3h ago, 2d ago.
  const queueAge=s=>{const time=Date.parse(s.created_at);if(!Number.isFinite(time))return '';const m=Math.max(0,Math.floor((Date.now()-time)/60000));return m<1?'Just now':m<60?`${m}m ago`:m<1440?`${Math.floor(m/60)}h ago`:`${Math.floor(m/1440)}d ago`;};
  // A row that can be approved from here shows what is decisive: who it goes to, its files and how it begins, or what a session is for.
  // That comes from one read of each such Signoff (its preview), cached by version, at most four reads at once.
  const recipientKinds=['message','email'],rowOperations=new Set(['sessions_start','schedules_session_set']);
  const factsCache=new Map(),factsBusy=new Set(),versionKey=s=>`${s.id}:${s.proposal_revision}:${s.payload_hash}`;
  const HOVER_TEXT=600,LINE_TEXT=200; // Characters of a long text kept in a row's hover and its second line; the card has all of it.
  const oneLine=v=>typeof v==='string'?v.replace(/\s+/g,' ').trim():'';
  const namesOf=v=>(Array.isArray(v)?v:v?[v]:[]).map(x=>oneLine(x?.filename||x?.name||x)).filter(Boolean);
  const hoverText=v=>{const t=typeof v==='string'?v.trim():'';return t.length>HOVER_TEXT?`${t.slice(0,HOVER_TEXT)}… (${t.length-HOVER_TEXT} more characters: open the row)`:t;};
  const labelled=(label,values)=>values.length?`${label}: ${values.join(', ')}`:'';
  // `key` is the version read, `ok` that everything decisive is there and the card itself could approve: only then is there an Approve button.
  function rowFacts(s,kind){
    const preview=s.preview||{},effects=(preview.effects||[]).map(e=>typeof e==='string'?e:e?.description).filter(e=>typeof e==='string');
    const effect=head=>effects.find(e=>e.startsWith(head))?.slice(head.length)||'';
    const fields=new Map();
    for(const change of preview.changes||[])if(change?.kind==='structured'&&change.resource?.resource_type!=='jobs')for(const field of change.fields||[])fields.set(field.path,field.after);
    const facts={key:versionKey(s),to:'',files:'',marks:'',said:'',hover:'',ok:false};
    if(kind==='approval'){
      // Its title names what is decided; the reason given for it is in the hover.
      facts.hover=hoverText(preview.rationale);
      facts.ok=typeof sgCompletePreview==='function'&&sgCompletePreview(s);
      return facts;
    }
    if(rowOperations.has(s.operation_name)){
      // A scheduled one says what and when in its effects; a single start in its own fields.
      const tasks=namesOf(fields.get('tasks')??fields.get('task')).map(task=>task.replace(/^\S+ · /,'')),workflow=oneLine(fields.get('workflow')),brief=fields.get('brief'),when=effect('When: ');
      const what=effect('What: ')||[...tasks,workflow&&`Workflow ${workflow}`,oneLine(brief)].filter(Boolean).join(' · ');
      facts.said=[oneLine(what),when].filter(Boolean).join(' · ').slice(0,LINE_TEXT);
      facts.hover=[hoverText(effect('What: ')||brief),labelled('Tasks',tasks),workflow&&`Workflow: ${workflow}`,
        fields.get('arguments')&&`Inputs: ${hoverText(JSON.stringify(fields.get('arguments')))}`,labelled('Toolkits',namesOf(fields.get('toolkits'))),
        effect('Toolkits: ')&&`Toolkits: ${effect('Toolkits: ')}`,when&&`When: ${when}`,effect('Change: ')&&`Change: ${effect('Change: ')}`].filter(Boolean).join('\n');
      facts.ok=!!what;
      return facts;
    }
    const platform=s.category==='platform_action',sent=platform?s.platform?.submission?.payload||{}:null;
    const value=name=>platform?sent[name]:fields.get(name);
    // A forward takes the files of the message it forwards along.
    const forwarded=/_forward$/.test(s.operation_name||'')||fields.get('forward_message_id')||effects.some(e=>e.startsWith('Forward source message '));
    const carried=forwarded&&effect('Source attachments: ')!=='None'?effect('Source attachments: ').split(', ').filter(Boolean):[];
    const to=namesOf(value('to')),cc=namesOf(value('cc')),bcc=namesOf(value('bcc'));
    const files=[...namesOf(value('file_name')),...namesOf(value('attachments')),...namesOf(value('media')),...carried];
    const at=platform?s.platform?.submission?.not_before:preview.not_before,later=Date.parse(at)>Date.now()&&typeof sgSendTime==='function'?`Goes out ${sgSendTime(at)}`:'';
    const subject=oneLine(value('subject')),body=value('text')??value('body')??value('message')??value('caption');
    // The recipient's name takes the title's place; a chat with no known name keeps the title and shows its id.
    const id=oneLine(value('chat_id')||value('conversation_id'));
    facts.to=(typeof sgSignoffRecipient==='function'&&sgSignoffRecipient(s))||(typeof sgAddressRecipient==='function'&&sgAddressRecipient(to))||'';
    if(files.length)facts.files=labelled(files.length>1?`${files.length} files`:'File',files);
    facts.marks=[!facts.to&&id?`To: ${id}`:'',labelled('Cc',cc),labelled('Bcc',bcc),later].filter(Boolean).join(' · ');
    facts.said=[subject,oneLine(body)].filter(Boolean).join(' — ').slice(0,LINE_TEXT);
    if(facts.files||facts.marks||facts.said)facts.hover=[labelled('To',to.length?to:[...new Set([facts.to,id].filter(Boolean))]),
      labelled('Cc',cc),labelled('Bcc',bcc),subject&&`Subject: ${subject}`,hoverText(body),labelled('Files',files),later].filter(Boolean).join('\n');
    const renderer=window.signoffMessageRenderer?.(s.operation_name);
    const whole=platform?typeof sgPlatformComplete==='function'&&sgPlatformComplete(s):!renderer?.preview||renderer.preview(preview,effects,s.operation_name)?.ok===true;
    facts.ok=whole&&!!(facts.to||id)&&!!(facts.said||files.length);
    return facts;
  }
  const signoffBase=s=>{
    if(s.review_project_id==null)return '/root/signoffs';
    const slug=(typeof state!=='undefined'&&state?.projects||[]).find(b=>b.id===s.review_project_id||b.project_id===s.review_project_id)?.slug;
    return slug?`/project/${encodeURIComponent(slug)}/signoffs`:null;
  };
  function fetchFacts(ls){
    if(typeof sgReadSignoff!=='function')return;
    const kind=ls.group;
    for(const s of groupList(kind, ls.host)){
      if(factsBusy.size>=4)break;
      if(!rowReads(kind,s))continue;
      const key=versionKey(s);
      if(factsCache.has(key)||factsBusy.has(key))continue;
      const base=signoffBase(s);
      if(base==null){factsCache.set(key,null);continue;}
      factsBusy.add(key);
      Promise.resolve().then(()=>sgReadSignoff(base,s.id)).then(read=>rowFacts(read,kind)).catch(()=>null).then(facts=>{
        factsCache.set(key,facts);factsBusy.delete(key);
        if(selected?.kind==='list')paintList(selected);
      });
    }
  }
  function queueRow(kind,s,name){
    const title=name?.(s.id)||s.title||'Signoff',age=queueAge(s),unread=signoffUnread(s.id),blocking=signoffBlocking(s),unsaved=notSaved.has(s.id);
    const first=rowFirstChoice(kind,s)||rowDraftAnswer(kind,s);
    // A question that is approved from here shows the beginning of what it asks to approve.
    const facts=first?.draft?{hover:hoverText(s.input.explanation)}:first?.label==='Approve'&&s.input.explanation?{said:oneLine(s.input.explanation).slice(0,LINE_TEXT),hover:hoverText(s.input.explanation)}:factsCache.get(versionKey(s));
    const to=facts?.to||'',shown=[facts?.files,facts?.marks,facts?.said].filter(Boolean),hover=facts?.hover?`${title}\n${facts.hover}`:recipientKinds.includes(kind)?title:'';
    const span=(part,value)=>value?`<span class="focus-queue-${part}">${esc(value)}</span>`:'';
    // Files stand beside the name; the line below carries where else it goes and how the text begins.
    const heading=`<span class="focus-queue-title">${esc(to||title)}</span>`,below=span('marks',facts?.marks)+span('said',facts?.said);
    const text=shown.length?`<span class="focus-queue-text"><span class="focus-queue-head">${heading}${span('files',facts.files)}</span>${below?`<span class="focus-queue-line">${below}</span>`:''}</span>`:heading;
    const label=`${groupOne[kind]}${to?` to ${to}`:''}: ${title}${shown.length?`, ${shown.join(', ')}`:''}${age?`, ${age}`:''}${blocking?', Blocking':''}${unread?', Unread':''}${unsaved?', Not saved':''}`;
    const row=`<button type="button" class="focus-queue-row" data-queue-id="${esc(s.id)}" data-unread="${unread}"${blocking?' data-blocking="true"':''}${unsaved?' data-not-saved="true"':''} aria-label="${esc(label)}"${hover?` title="${esc(hover)}"`:''}>${signoffIcon(s)}${text}<span class="focus-queue-meta">${esc(age)}</span>${unsaved?'<span class="focus-queue-notsaved">Not saved</span>':''}${unread?'<span class="focus-queue-dot" aria-hidden="true"></span>':''}</button>`;
    // A message, email, session start, session schedule or other change waiting for approval, whose row shows all of it that is decisive, shows an Approve button on
    // hover, where the age was; so does a draft; something to read shows an Acknowledge button; a question shows its first choice by name. A Signoff with unsaved edits shows none.
    // A touch screen always shows the button, so there a question with real choices has none and opens its card (css: focus-queue-answer).
    const action=rowApprovable(kind,s)?'approve':rowAcknowledgeable(kind,s)?'acknowledge':first?'answer':'';
    if(!action||unsaved)return row+rowError(s.id);
    const plainApprove=first?.id==='approve'||!!first?.draft&&!first.id;
    const busy=rowBusy.has(s.id),verb={approve:['Approve','Approving…'],acknowledge:['Acknowledge','Acknowledging…'],answer:[first?.label,'Answering…']}[action];
    const answer=action==='answer'?` data-choice-id="${esc(first.id)}" title="${esc(first.label)}"`:'';
    return `<div class="focus-queue-item" data-approvable="true"${busy?' data-busy="true"':''}>${row}<button type="button" class="focus-queue-approve${action==='answer'&&!plainApprove?' focus-queue-answer':''}" data-approve-id="${esc(s.id)}" data-row-action="${action}"${answer} data-seen="${esc(action==='approve'?facts.key:versionKey(s))}" aria-label="${esc(`${action==='answer'?first.draft&&plainApprove?'Approve':`Answer ${first.label}`:verb[0]}: ${to||title}`)}"${busy?' disabled':''}>${action==='answer'&&!busy?`<span class="focus-queue-answer-name">${esc(first.label)}</span>`:esc(busy?verb[1]:verb[0])}</button></div>${rowError(s.id)}`;
  }
  // Why the last answer given from a row was refused, under that row until it is tried again or leaves the list.
  const rowErrors=new Map(),rowError=id=>rowErrors.has(id)?`<p class="focus-queue-error" role="alert">${esc(rowErrors.get(id))}</p>`:'';
  // A question is answered from its row with its first choice, the name on the button; one that is an Approve or Reject answers Approve,
  // as its card's Approve button does. A question that wants a written answer, offers no choices or is a form of several questions has
  // no button: it is answered on its card.
  const rowFirstChoice=(kind,s)=>{
    const f=s?.input;
    if(kind!=='question'||s.category!=='input_request'||s.state!=='pending'||!f||!['question','request'].includes(f.kind)||'schema_version' in f||'questions' in f
      ||f.notes_required||!['single','multiple'].includes(f.selection_mode)||!Array.isArray(f.choices)||!f.choices.length)return null;
    const ids=f.choices.map(c=>c?.id).sort();
    if(f.selection_mode==='single'&&ids.length===2&&ids[0]==='approve'&&ids[1]==='reject')return {id:'approve',label:'Approve'};
    const c=f.choices[0];
    return typeof c?.id==='string'&&typeof c.label==='string'&&c.label.trim()?{id:c.id,label:c.label.trim()}:null;
  };
  // A draft is approved from its row as it stands, with no note, as its card's Approve button does. One that must have a choice made shows its
  // first choice, as a question does; one that wants a note, or has a required text still empty, is answered on its card.
  const rowDraftAnswer=(kind,s)=>{
    const f=s?.input;
    if(kind!=='approval'||s.state!=='pending'||typeof sgIsDraftReview!=='function'||!sgIsDraftReview(s)||f.notes_required
      ||!Array.isArray(f.draft_fields)||!f.draft_fields.length||sgDraftProblem(s,sgDraftValues(s),true))return null;
    if(!f.selection_required)return {id:'',label:'Approve',draft:true};
    const c=f.choices?.[0];
    return typeof c?.id==='string'&&typeof c.label==='string'&&c.label.trim()?{id:c.id,label:c.label.trim(),draft:true}:null;
  };
  // Messages, emails, session starts, session schedules and the other changes in the Signoffs list are approved from their row: their own
  // card is a plain Approve or Reject.
  // Where the row cannot show the decisive thing (rowFacts), it has no button and opens the card.
  const rowReads=(kind,s)=>s.category!=='input_request'&&(kind==='approval'||recipientKinds.includes(kind)||rowOperations.has(s.operation_name));
  const rowApprovable=(kind,s)=>rowReads(kind,s)&&s.state==='pending'&&!!factsCache.get(versionKey(s))?.ok;
  // Something to read is acknowledged from its row with no comment, as its card's Acknowledge button does with an empty comment box.
  const rowAcknowledgeable=(kind,s)=>kind==='read'&&s.category==='input_request'&&s.input?.kind==='acknowledge'&&s.state==='pending';
  const rowBusy=new Set();
  // Acts only on what the row showed: `seen` is the version it was built from. A fresh read (following the owner's edits and replacements)
  // gives the version to decide; when that is another one, nothing is sent and its card opens instead.
  async function approveRow(group,id,ls,action='approve',choiceId='',seen=''){
    const s=groupList(group, ls.host).find(item=>item.id===id);
    if(!s||rowBusy.has(id))return;
    const ack=action==='acknowledge',answer=action==='answer';
    if(ack?!rowAcknowledgeable(group,s):answer?(rowFirstChoice(group,s)||rowDraftAnswer(group,s))?.id!==choiceId:!rowApprovable(group,s))return;
    const verb=ack?'acknowledge':answer?'answer':'approve';
    let changed=null;
    rowErrors.delete(id);rowBusy.add(id);paintList(ls);
    try{
      const base=signoffBase(s);
      if(base==null||typeof sgReadSignoff!=='function')throw new Error(`Could not ${verb} from the list.`);
      let read=await sgReadSignoff(base,id);
      for(let hops=0;hops<8&&read.superseded_by_id;hops++)read=await sgReadSignoff(base,read.superseded_by_id);
      if(read.state!=='pending'||read.superseded_by_id)throw new Error('Already decided elsewhere.');
      if(versionKey(read)!==seen)changed=read;
      else{
        const fields={proposal_revision:read.proposal_revision,payload_hash:read.payload_hash,expected_status_revision:read.status_revision,idempotency_key:newRequestId()};
        const draft=answer&&rowDraftAnswer(group,read);
        if(answer&&!draft&&!rowFirstChoice(group,read))throw new Error('Answer it on its card.');
        const body=ack?fields:draft?{...fields,notes:'',selected_choices:choiceId?[choiceId]:[],draft_values:{...sgDraftValues(read)},draft_answer:'approve'}
          :answer?{...fields,notes:'',selected_choices:[choiceId]}:{...fields,feedback:null};
        const data=coreData(await post(`${base}/${encodeURIComponent(read.id)}/${ack||answer?'respond':'approve'}`,body));
        if(!data.signoff||data.signoff.id!==read.id)throw new Error('The decision response could not be verified.');
        if(typeof storeLocalChange==='function')storeLocalChange('signoffs',read.review_project_id??null);
      }
    }catch(error){rowErrors.set(id,error.message||`Could not ${verb}.`);}
    finally{rowBusy.delete(id);void refreshSignoffs(true);paintList(ls);}
    if(!changed)return;
    say('This changed since the list showed it. Check it on its card.',{at:ls.host});
    if(selected===ls&&ls.handle?.isCurrent?.())await selectEntry(listEntry(group,changed),ls.host,group);
  }
  // The reminders list is a sibling of the Signoff lists: the same surface, rows and repaint, fed by the due reminders (oldest due first).
  const dueTime = r => Date.parse(r.due_at || r.at) || 0;
  const listItems = (group, host) => group === 'reminders' ? [...dueReminders].sort((a,b)=>dueTime(a)-dueTime(b)) : groupList(group, host);
  const listId = (group,item) => group === 'reminders' ? item.reminder_id : item.id;
  const listEntry = (group,item) => group === 'reminders' ? {kind:'reminder',id:item.reminder_id,item} : {kind:'signoff',id:item.id,item};
  function reminderRow(r) {
    const age = r.due_at || r.at ? queueAge({created_at:r.due_at || r.at}) : '', unread = reminderUnread(r);
    const row = `<button type="button" class="focus-queue-row" data-queue-id="${esc(r.reminder_id)}" data-unread="${unread}" aria-label="${esc(`Reminder: ${r.text}${age?`, due ${age}`:''}${unread?', Unread':''}`)}"><span class="attention-signoff" aria-hidden="true">${reminderIcon}</span><span class="focus-queue-title">${esc(r.text)}</span><span class="focus-queue-meta">${esc(age)}</span>${unread?'<span class="focus-queue-dot" aria-hidden="true"></span>':''}</button>`;
    // A due reminder shows a Done button on hover that dismisses it, as right-click on the row does.
    const busy=rowBusy.has(r.reminder_id);
    return `<div class="focus-queue-item" data-approvable="true"${busy?' data-busy="true"':''}>${row}<button type="button" class="focus-queue-approve" data-approve-id="${esc(r.reminder_id)}" data-row-action="done" aria-label="${esc(`Done: ${r.text}`)}"${busy?' disabled':''}>${busy?'Done…':'Done'}</button></div>${rowError(r.reminder_id)}`;
  }
  async function dismissRow(id,ls){
    const reminder=dueReminders.find(r=>r.reminder_id===id);
    if(!reminder||rowBusy.has(id))return;
    rowErrors.delete(id);rowBusy.add(id);paintList(ls);
    try{await remindersDismissDue(reminder);}catch(error){rowErrors.set(id,error.message||'Could not mark the reminder done.');}
    finally{rowBusy.delete(id);paintList(ls);}
  }
  function paintList(ls) {
    const session = ls.handle;
    if (!session?.isCurrent?.()) return;
    const list = listItems(ls.group, ls.host);
    if (!list.length) { void session.close(); return; }
    for (const id of [...rowErrors.keys()]) if (!list.some(item=>listId(ls.group,item)===id)) rowErrors.delete(id);
    session.setTitle(`${groupLabels[ls.group]} · ${list.length}`);
    const html = `<div class="focus-queue-list">${list.map(s=>ls.group==='reminders'?reminderRow(s):queueRow(ls.group,s,signoffMounts.get(ls.host)?.name)).join('')}</div>`;
    fetchFacts(ls);
    if (ls.html === html) return;
    const focused = document.activeElement, id = ls.box.contains?.(focused) ? focused?.dataset?.queueId : null;
    ls.box.innerHTML = html; ls.html = html;
    if (id) [...(ls.box.querySelectorAll?.('[data-queue-id]') || [])].find(row=>row.dataset.queueId===id)?.focus({preventScroll:true});
  }
  async function openList(group,host) {
    if (selected?.kind === 'list' && selected.group === group && selected.host === host && selected.handle?.isCurrent?.()) return;
    if (!listItems(group, host).length) return;
    const previous = selected, ls = {kind:'list',group,host,key:`list:${group}`,handle:null,box:null};
    selected = ls; paintSelection();
    const restore = () => { if (selected === ls) { selected = previous?.handle?.isCurrent?.()?previous:null; paintSelection(); } };
    try {
      const handle = await window.focusExpansion.open({title:`${groupLabels[group]} · ${listItems(group, host).length}`,mount(box,session) {
        ls.box = box; ls.handle = session;
        box.addEventListener('click',event=>{
          const approve = event.target.closest?.('[data-approve-id]');
          if (approve && approve.dataset.rowAction==='done') { void dismissRow(approve.dataset.approveId,ls); return; }
          if (approve) { void approveRow(group,approve.dataset.approveId,ls,approve.dataset.rowAction||'approve',approve.dataset.choiceId||'',approve.dataset.seen||''); return; }
          const row = event.target.closest?.('[data-queue-id]'), item = row && listItems(group, host).find(s=>listId(group,s)===row.dataset.queueId);
          if (item) void selectEntry(listEntry(group,item),host,group);
        });
        // Right-click on a reminder row dismisses that reminder, as right-click on its bell did.
        if (group === 'reminders') box.addEventListener('contextmenu',event=>{
          const row = event.target.closest?.('[data-queue-id]');
          if (!row || !dueReminders.some(r=>r.reminder_id===row.dataset.queueId)) return;
          event.preventDefault();
          void dismissRow(row.dataset.queueId,ls);
        });
        // Right-click on a Signoff row clears its notification (the unread dot), or sets it again if it was already clear.
        else box.addEventListener('contextmenu',event=>{
          const row = event.target.closest?.('[data-queue-id]'), item = row && groupList(group, host).find(s=>s.id===row.dataset.queueId);
          if (!item) return;
          event.preventDefault();
          toggleRead([item]);
        });
        session.onDispose(()=>clearSelection(ls));
        paintList(ls);
        if (typeof sgPrefetch==='function') whenIdle(()=>{
          const isCurrent = () => selected === ls && session.isCurrent?.();
          if (!isCurrent()) return;
          for (const s of groupList(group, host).slice(0,3)) sgPrefetch('scope:global',s.id,s.review_project_id??null,isCurrent);
        });
      }});
      if (!handle) restore();
    } catch (error) { restore(); failed(error,host); }
  }
  // fromList: the group whose list opened this Signoff; deciding returns to that list and a header button goes back to it.
  async function selectEntry(entry,host,fromList) {
    if (selected?.host === host && selected.key === entryKey(entry) && selected.handle?.isCurrent?.()) return;
    const previous = selected, session = {entry,host,key:entryKey(entry),order:entries(host).map(entryKey),handle:null};
    selected = session; paintSelection();
    const hooks = {onClose:()=>clearSelection(session),onResolved:(_,put)=>void finishEntry(session,put?.snoozedUntil),onSelectedItem:item=>{selectedSignoff(session,item);readAhead(session);}};
    session.opening = (async()=>{
      const item = entry.item, mount = signoffMounts.get(host);
      if (entry.kind === 'reminder') return remindersOpenDetail(item,{onClose:hooks.onClose,onChange:(next,op)=>{
        if (next && (next.state !== 'due' || next.occurrence_id !== item.occurrence_id)) hooks.onResolved();
        if (op !== 'schedules_get') void refreshSignoffs(false,['reminders']);
      }});
      if (mount?.opener) return mount.opener({type:'signoff',id:item.id,title:item.title,label:item.title,
        review_project_id:item.review_project_id??null,project_id:item.review_project_id??null,
        category:item.category,review_scope:item.review_scope,status_revision:item.status_revision},hooks);
      return sgFocusOpen(item.title || 'Signoff',{workspace:()=> 'scope:global',global:true,
        category:item.category,item:()=>({id:session.entry.id,projectId:session.entry.item.review_project_id,statusRevision:session.entry.item.status_revision,row:session.entry.item}),
        onResolved:hooks.onResolved,onSelectedItem:hooks.onSelectedItem,
        ...(item.proposal_revision != null && item.payload_hash ? {expectedBinding:{signoff_id:item.id,
          proposal_revision:item.proposal_revision,payload_hash:item.payload_hash,actionable:item.actionable!==false}} : {})},
        ()=>{hooks.onClose();});
    })();
    try {
      session.handle = await session.opening;
      if (!session.handle && selected === session) { selected = previous?.handle?.isCurrent?.()?previous:null; paintSelection(); }
      else {
        session.handle?.onDispose?.(hooks.onClose);
        if (fromList && session.handle?.addHeaderAction) {
          const back = document.createElement('button');
          back.type = 'button'; back.className = 'focus-queue-back'; back.setAttribute('aria-label',`Back to ${groupLabels[fromList]}`);
          back.innerHTML = `<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m15 5-7 7 7 7"/></svg><span>${esc(groupLabels[fromList])}</span>`;
          // It stands in Close's place (css/agent-focus.css), so with nothing left in the list it closes.
          back.addEventListener('click',()=>{if(listItems(fromList,host).length)void openList(fromList,host);else void session.handle?.close?.();});
          const focused = document.activeElement?.matches?.('.agfocus-close');
          session.handle.addHeaderAction(back);
          if (focused) back.focus({preventScroll:true});
        }
      }
    } catch (error) {
      if (selected === session) { selected = previous?.handle?.isCurrent?.()?previous:null; paintSelection(); }
      failed(error,host);
    }
  }
  const reminderIcon=typeof SG_BELL==='string' ? SG_BELL : '';
  const viewedIds=item=>item.viewed_ids?.length?item.viewed_ids:[item.id];
  const remaining=()=>items.filter(item=>!viewedIds(item).every(id=>acknowledged.has(id)));
  const destination=item=>{
    if(item.kind==='global' && item.agent_id)return JSON.stringify(['global',item.agent_id]);
    if(item.kind==='thread' && item.thread_id)return JSON.stringify(['thread',item.thread_id]);
    if(item.kind==='thread' && item.source?.id)return JSON.stringify(['thread',item.agent_id,item.source.type,item.source.project_id || item.project || null,item.source.id]);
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
  const sessionOperations=new Set(['sessions_start','schedules_session_set','sessions_type_save']);
  const signoffPaths={
    message:'M21 11.5a8.5 8.5 0 0 1-8.5 8.5 9 9 0 0 1-4-.9L3 21l1.9-5.5a9 9 0 0 1-.9-4A8.5 8.5 0 0 1 12.5 3H13a8.5 8.5 0 0 1 8 8v.5Z',
    email:'M3 5h18v14H3zM3 5l9 7 9-7',
    approval:'M9 5H5v16h14V5h-4M9 3h6v4H9zM8 14l3 3 5-6',
    read:'M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12ZM12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6Z',
    request:'M12 20a8 8 0 1 0 0-16 8 8 0 0 0 0 16Z',
    // A Delta proposal of the Learning Applier (a proposed change to the agents, learned from experience): a graduation cap.
    learning:'M2 9l10-5 10 5-10 5L2 9ZM6 11v5c0 1.5 3 3 6 3s6-1.5 6-3v-5M22 9v6',
    // A rule an agent filed from the owner's words, for the owner to approve: the brain of Context's Learning section.
    rule:'M12 5a3 3 0 1 0-5.997.125 4 4 0 0 0-2.526 5.77 4 4 0 0 0 .556 6.588A4 4 0 1 0 12 18ZM12 5a3 3 0 1 1 5.997.125 4 4 0 0 1 2.526 5.77 4 4 0 0 1-.556 6.588A4 4 0 1 1 12 18ZM15 13a4.5 4.5 0 0 1-3-4 4.5 4.5 0 0 1-3 4M17.6 6.5a3 3 0 0 0 .4-1.375M6.003 5.125A3 3 0 0 0 6.401 6.5M3.477 10.896a4 4 0 0 1 .585-.396M19.938 10.5a4 4 0 0 1 .585.396M6 18a4 4 0 0 1-1.967-.516M19.967 17.484A4 4 0 0 1 18 18',
    // A session start, scheduled session creation, or agent type save (sessions_start, schedules_session_set, sessions_type_save): the Expert agents lightning bolt.
    session:'M4 14a1 1 0 0 1-.78-1.63l9.9-10.2a.5.5 0 0 1 .86.46l-1.92 6.02A1 1 0 0 0 13 10h7a1 1 0 0 1 .78 1.63l-9.9 10.2a.5.5 0 0 1-.86-.46l1.92-6.02A1 1 0 0 0 11 14z',
  };
  // A Delta proposal's approval request is filed under a request key of its own (experience/operations.py REQUEST_PREFIX).
  const isDeltaProposal=s=>typeof s?.request_key==='string' && s.request_key.startsWith('agentic-delta-proposal:');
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
  // A Signoff's kind, in classification order: filing, browser, read, learning, question, request, rule, email, message, session, approval.
  const restKind=s=>toRead(s) ? 'read' : isDeltaProposal(s) ? 'learning' : asks(s) ? askKind(s) : s.operation_name==='experience_rule_check' ? 'rule' : (window.signoffMessageRenderer?.(s.operation_name)?.email || /^(account_email_|email_)(send|reply|forward)$/.test(s.operation_name || ''))
      || ['email.send','email.batch'].includes(s.platform?.submission?.tool) ? 'email'
      : (messageOperations.has(s.operation_name) || window.signoffMessageRenderer?.(s.operation_name)?.message) ? 'message'
      : sessionOperations.has(s.operation_name) ? 'session' : 'approval';
  const signoffKind=s=>s.operation_name==='timeline_file' ? 'filing' : !toRead(s) && askKind(s)==='browser_action' ? 'browser' : restKind(s);
  const signoffIcon=s=>{
    if(s.operation_name==='timeline_file' && timelineIcon())return `<span class="attention-signoff" data-signoff-kind="filing" aria-hidden="true">${timelineIcon()}</span>`;
    if(!toRead(s) && askKind(s)==='browser_action' && browserIcon())return `<span class="attention-signoff" data-signoff-kind="browser" aria-hidden="true">${browserIcon()}</span>`;
    if(s.operation_name==='expert_message_send')return `<span class="attention-signoff" data-signoff-kind="expert" aria-hidden="true"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round"><path d="${signoffPaths.session}"/></svg></span>`;
    const kind=restKind(s);
    // A question is the font's own bold "?"; every other kind is a drawn icon.
    const mark=kind==='question' ? '<text x="12" y="20" text-anchor="middle" font-family="Inter, system-ui, sans-serif" font-size="22" font-weight="600" fill="currentColor" stroke="none">?</text>' : `<path d="${signoffPaths[kind]}"/>`;
    return `<span class="attention-signoff" data-signoff-kind="${kind}" aria-hidden="true"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round">${mark}</svg></span>`;
  };
  const icon=item=>item.kind==='signoff'
    ? signoffIcon(item)
    : typeof identityAvatar==='function' ? identityAvatar('agent',item.agent_name,{agent_id:item.agent_id,...(typeof globalAgentProfile==='function'?globalAgentProfile(item.agent_id):null),...item.presentation}) : '<span aria-hidden="true">✉</span>';
  const label=item=>item.kind==='signoff'?(toRead(item)?'Attention · ':askKind(item)==='question'?'Question · ':askKind(item)==='request'?'Request · ':askKind(item)==='browser_action'?'Browser · ':'Review · ')+item.title:item.agent_name+' · '+item.text;
  const button=item=>`<button type="button" class="attention-chip" data-attention-key="${esc(item.id)}" title="${esc(label(item))}\nRight-click to dismiss" aria-label="${esc(label(item))}">${icon(item)}<span class="attention-label">${esc(item.kind==='signoff'?item.title:item.text)}</span></button>`;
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
  const calendarVisible=()=>{const now=Date.now();return calendarRows.filter(row=>row.appear<=now && !(row.retire<=now) && !discardedKeys.has(row.key) && !pendingDiscards.has(row.key));};
  // The next timed event starting within 30 minutes (all-day events never; discards ignored): the Calendar launcher's yellow dot.
  const CALENDAR_SOON_MS=30*60000;
  const calendarSoon=now=>calendarRows.filter(row=>typeof row.event?.start==='string' && row.event.start.length!==10 && Date.parse(row.event.start)>now && Date.parse(row.event.start)-CALENDAR_SOON_MS<=now)
    .sort((a,b)=>Date.parse(a.event.start)-Date.parse(b.event.start))[0];
  // The launcher repaints its label and title, so the event uses aria-description and separate data attributes.
  function paintCalendarDot(host,now){
    const launcher=host.closest?.('.agfocus-surfaces')?.querySelector?.('[data-focus-surface="calendar"]');
    if(!launcher)return;
    const row=calendarSoon(now);
    if(!row){for(const name of ['data-calendar-soon','data-calendar-soon-label','aria-description'])if(launcher.hasAttribute(name))launcher.removeAttribute(name);return;}
    const start=new Date(row.event.start),time=typeof calendarTime==='function'?calendarTime(start):start.toLocaleTimeString([],{hour:'numeric',minute:'2-digit'});
    const text=`Event soon: ${row.event.title||'Untitled event'} at ${time}`;
    launcher.setAttribute('data-calendar-soon','true');launcher.setAttribute('data-calendar-soon-label',text);launcher.setAttribute('aria-description',text);
  }
  // The coordinator's timeline filings held for the owner's review: two or more collapse into one chip that opens them together.
  const isFiling=s=>s.operation_name==='timeline_file';
  // A pending Signoff that work is waiting on: its chip and its row carry a red frame.
  const signoffBlocking=s=>s?.state==='pending' && !!s.attention?.blocking;
  // Every kind but a filing (which has its own chip above) collapses into one queue chip with a count; the list is oldest first, and after one is closed the next most recent opens.
  const groupKinds=['approval','request','rule','browser','message','email','learning','read','question','session'];
  const groupLabels={approval:'Signoffs',request:'Requests',rule:'Rules',browser:'Browser actions',message:'Messages',email:'Emails',learning:'Learning',read:'To read',question:'Questions',session:'Sessions',reminders:'Reminders'};
  // After one is closed, the next to open is the most recent one older than it (walking down from newest), else the newest left.
  const createdTime=s=>Date.parse(s?.created_at)||0;
  const newestNext=(list,closed,time)=>{
    const rest=list.filter(item=>(item.id??item.reminder_id)!==(closed?.id??closed?.reminder_id)).sort((a,b)=>time(b)-time(a));
    const t=time(closed);return rest.find(item=>time(item)<=t)||rest[0];
  };
  const groupList=(kind,host)=>{const at=s=>Date.parse(s.created_at);return shownSignoffs(host).filter(s=>signoffKind(s)===kind).sort((a,b)=>at(a)-at(b)||0);};
  const unconfirmed=()=>signoffsRemembered?' disabled data-unconfirmed="true"':'';
  // The plain approvals' chip always wears the clipboard; a message to an Expert agent among them keeps its bolt on its own row.
  const groupChip=(kind,list)=>{
    const unread=!signoffsRemembered && list.some(s=>signoffUnread(s.id)),blocking=list.some(signoffBlocking),unsaved=list.some(s=>notSaved.has(s.id)),label=groupLabels[kind];
    return `<button type="button" class="focus-signoff-chip focus-group-chip" data-signoff-group="${kind}" data-unread="${unread}"${unconfirmed()}${blocking?' data-blocking="true"':''}${unsaved?' data-not-saved="true"':''} aria-label="${label} · ${list.length}${blocking?' · Blocking':''}${unread?' · Unread':''}${unsaved?' · Not saved':''}" title="${label} (${list.length})${blocking?' (blocking)':''}${unsaved?' (not saved)':''}\nRight-click to mark ${unread?'read':'unread'}">${signoffIcon(kind==='approval'?{}:list[0])}${chipWord(label,unsaved)}<span class="focus-group-count">${list.length}</span></button>`;
  };
  // Every due reminder is one bell chip with a count; its list opens on click.
  const remindersChip=list=>{
    const unread=list.some(reminderUnread);
    return `<button type="button" class="focus-signoff-chip focus-group-chip" data-reminder-group="reminders" data-unread="${unread}" aria-label="Reminders · ${list.length}${unread?' · Unread':''}" title="Reminders (${list.length})">${reminderIcon}${chipWord('Reminders')}<span class="focus-group-count">${list.length}</span></button>`;
  };
  const filingsChip=(list=signoffs.filter(isFiling))=>{return `<button type="button" class="focus-signoff-chip focus-filings-chip" data-filings-group data-unread="${!signoffsRemembered && list.some(s=>signoffUnread(s.id))}"${unconfirmed()} aria-label="Filings to review · ${list.length}" title="Filings to review (${list.length})">${signoffIcon(list[0])}${chipWord('Filings')}<span class="focus-filings-count">${list.length}</span></button>`;};
  // Each filing has its own Approve and Reject with an optional note to the coordinator; Approve all calls the ordinary approve
  // route once per filing still waiting, in order. Each failure is reported against its own card.
  function filingsOpen(queueHost){
    return window.focusExpansion.open({title:'Filings to review',mount(host){
      const box=document.createElement('div');box.className='filings-review';host.append(box);
      const cards=new Map(),renderer=window.signoffMessageRenderer?.('timeline_file');
      let busy=false,alive=true,summary='',loadError='';
      const preview=c=>renderer?.preview(c.s.preview);
      const approvable=c=>!!c.s && c.s.state==='pending' && !c.done && preview(c)?.ok===true;
      const actions=c=>approvable(c)?`<div class="filing-actions"><input type="text" class="filing-note" data-filing-note maxlength="2000" placeholder="${c.s.rejection_requires_message?'Reason (required to reject)':'Note to the coordinator (optional)'}" aria-label="Note to the coordinator" value="${esc(c.note||'')}"${busy?' disabled':''}><button type="button" class="btn-line sg-reject" data-filing-decide="reject"${busy?' disabled':''}>Reject</button><button type="button" class="btn-main sg-approve" data-filing-decide="approve"${busy?' disabled':''}>Approve</button></div>`:'';
      function paint(){
        if(!alive)return;
        const list=[...cards.values()],ready=list.filter(approvable).length;
        box.innerHTML=`<div class="filings-bar"><button type="button" class="btn-main sg-approve" data-filings-approve-all${busy||!ready?' disabled':''}>${busy?'Working…':`Approve all (${ready})`}</button></div>`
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
        const ids=shownSignoffs(queueHost).filter(isFiling).map(s=>s.id);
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
  const CHIP_KEYS=['data-reminder-group','data-signoff-key','data-signoff-group'];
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
  // The words show while the whole strip fits in its row; a full row falls back to icons, whose names stay in their labels.
  function fitChips(host){
    if(!host.classList?.contains('agfocus-surface-board'))return;
    host.removeAttribute('data-tight');
    if(host.scrollWidth>host.clientWidth+1)host.setAttribute('data-tight','');
  }
  function paintSignoffs(){
    for(const [host,mount] of signoffMounts){
      if(!host.isConnected){signoffMounts.delete(host);continue;}
      // One bell chip for all due reminders leads the row; the Calendar launcher's dot is set here too.
      paintCalendarDot(host,Date.now());
      const due=mount.filter||!dueReminders.length?'':remindersChip(dueReminders);
      const recovery=mount.filter?'':recoveryCount ? '<button type="button" class="btn-line btn-sm" data-reminder-recovery>Unconfirmed reminder changes</button>' : '';
      const listed=shownSignoffs(host), filings=listed.filter(isFiling);
      const grouped=filings.length>1;
      const markup=due+recovery+(grouped?filingsChip(filings):'')+listed.filter(s=>!groupKinds.includes(signoffKind(s)) && !(grouped && isFiling(s))).map(s=>{const title=mount.name?.(s.id)||s.title,unread=!signoffsRemembered && signoffUnread(s.id),unsaved=notSaved.has(s.id);const blocking=signoffBlocking(s);return `<button type="button" class="focus-signoff-chip" data-signoff-key="${esc(s.id)}" data-unread="${unread}"${unconfirmed()}${blocking?' data-blocking="true"':''}${unsaved?' data-not-saved="true"':''} aria-label="${toRead(s)?'Read':askKind(s)==='question'?'Question':askKind(s)==='request'?'Request':askKind(s)==='browser_action'?'Browser action':'Review'} ${esc(title)}${blocking?' · Blocking':''}${unread?' · Unread':''}${unsaved?' · Not saved':''}" title="${esc(title)}${blocking?' (blocking)':''}${unsaved?' (not saved)':''}\nRight-click to mark ${unread?'read':'unread'}">${signoffIcon(s)}${chipWord('Filing',unsaved)}</button>`;}).join('')+groupKinds.map(kind=>{const list=groupList(kind,host);return list.length?groupChip(kind,list):'';}).join('');
      // A failed read shows no button: each source reads again on its own timer, on tab return and on the next change.
      const html=markup;
      if(host._signoffHTML!==html){
        const focused=document.activeElement, key=host.contains?.(focused) && focused?.matches?.(CHIP_SELECTOR) ? chipKey(focused) : null;
        patchChips(host,html);host._signoffHTML=html;host.hidden=!markup;fitChips(host);
        if(key)[...host.querySelectorAll(CHIP_SELECTOR)].find(chip=>chipKey(chip)===key)?.focus({preventScroll:true});
      }
      host.hidden=!markup;
    }
    notifyCalendar();
    paintSelection();
    if(selected?.kind==='list')paintList(selected);
    // The first Signoff after a first walkthrough gets the walkthrough's pointer once; onboarding decides whether it is due.
    if(!signoffsRemembered){if(signoffs.length && typeof onboarding!=='undefined')onboarding.signoffHint();}
  }
  async function loadSignoffs(){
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
      signoffs=[...new Map(rows.filter(s=>s.state==='pending' && !resolved.has(occurrenceKey({kind:'signoff',id:s.id,item:s}))).map(s=>[s.id,s])).values()];signoffsError='';sources.signoffs.okAt=Date.now();
      signoffsRemembered=false;writeRemembered();
      if(typeof sgPruneDetails==='function')sgPruneDetails(rows.filter(s=>s.state==='pending').map(s=>s.id));
      for(const id of [...notSaved])if(!signoffs.some(s=>s.id===id))notSaved.delete(id);
    }catch(e){signoffsError=e.message;if(accessLost(e)){signoffs=[];signoffsRemembered=false;sources.signoffs.okAt=0;}}
    finally{paintSignoffs();}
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
    const chip=event.target.closest('[data-signoff-key],[data-signoff-group]');if(!chip || !event.currentTarget.contains(chip))return;
    if(chip.dataset.unconfirmed)return;
    const list=chip.dataset.signoffGroup ? groupList(chip.dataset.signoffGroup,event.currentTarget) : [signoffs.find(item=>item.id===chip.dataset.signoffKey)].filter(Boolean);
    if(!list.length)return;
    event.preventDefault();
    toggleRead(list);
  }
  function toggleRead(list){
    const keyOf=s=>`signoff:${s.id}:${s.proposal_revision}:${s.payload_hash}`;
    // A queue chip with any unread Signoff marks the whole queue read; otherwise the whole queue unread.
    if(list.some(s=>signoffUnread(s.id))){
      if(list.map(s=>pendingUnread.delete(s.id)).includes(true))paintSignoffs();
      void acknowledge(list.flatMap(s=>[keyOf(s),...signoffRows(s.id).flatMap(viewedIds)]),true);
      return;
    }
    const keys=list.map(keyOf);
    keys.forEach(key=>acknowledged.delete(key));list.forEach(s=>pendingUnread.add(s.id));paintSignoffs();
    const settle=()=>list.forEach(s=>pendingUnread.delete(s.id));
    void persist({unviewed:keys},settle,settle,'Not marked as unread.');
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
  // A repaint at least once a minute (on the minute) while a Focus strip is mounted, so the Calendar dot comes and goes on time.
  let minuteTimer;
  function armMinute(){clearTimeout(minuteTimer);minuteTimer=setTimeout(()=>{if(signoffMounts.size){paintSignoffs();armMinute();}},60050-Date.now()%60000);}
  function signoffClick(event){
    if(event.target.closest('[data-reminder-recovery]')){void remindersOpenUnconfirmed();return;}
    const remembered=event.target.closest('[data-unconfirmed]');
    if(remembered && remembered.dataset?.unconfirmed)return;
    if(event.target.closest('[data-filings-group]')){const host=event.currentTarget;void filingsOpen(host).catch(e=>failed(e,host));return;}
    const queue=event.target.closest('[data-signoff-group],[data-reminder-group]');
    // The list has no Close button: its chip toggles it.
    if(queue){const group=queue.dataset.reminderGroup?'reminders':queue.dataset.signoffGroup;if(selected?.kind==='list' && selected.group===group && selected.host===event.currentTarget && selected.handle?.isCurrent?.()){void selected.handle.close();return;}
      // A queue of one has nothing to choose from: its only item opens at once, with no list in between.
      const only=listItems(group,event.currentTarget);if(only.length===1){void selectEntry(listEntry(group,only[0]),event.currentTarget);return;}
      void openList(group,event.currentTarget);return;}
    const chip=event.target.closest('[data-signoff-key]');
    const entry=chip && entries(event.currentTarget).find(item=>entryKey(item)===chipKey(chip));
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
  const shownHost=()=>[...signoffMounts.keys(),...mounts].find(host=>host.isConnected)||null;
  // `failure` is what to say when the owner's own click was not saved; something that was marked as seen by itself says nothing.
  // Serialize additive preference writes. An older poll cannot restore a dismissed
  // item, and one completed dismissal cannot be discarded by another in flight.
  function persist(change,rollback,done,failure){
    saving++;generation++;
    const saved=writes.then(async()=>{
      const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),15000);
      try{
        const data=coreData(await post('/root/attention-queue',change,{signal:controller.signal}));
        acceptQueue(data);error='';queueOkAt=Date.now();done?.();paintAll();
      }catch(e){rollback();paintAll();if(failure)say(`${failure} ${e.name==='AbortError'?'Qorqbot took too long to answer. Try again.':e.message}`,{at:shownHost(),error:true});}
      finally{
        clearTimeout(timeout);
        saving--;
        if(!saving && refreshAfterSave){refreshAfterSave=false;void refresh();}
      }
    });
    writes=saved.catch(()=>{});return saved;
  }
  function acknowledge(ids,own=false){
    const keys=[...new Set(ids || [])].filter(id=>!acknowledged.has(id));
    if(!keys.length)return Promise.resolve();
    keys.forEach(id=>acknowledged.add(id));
    // Clear every mounted copy immediately; keep the source rows for rollback on failure.
    paintAll();
    return persist({viewed:keys},()=>keys.forEach(id=>acknowledged.delete(id)),null,own?'Not marked as read.':'');
  }
  // Right-click on a calendar chip: gone at once, kept off the strip by the server, never touching the provider event.
  function discardCalendar(key){
    if(!key || pendingDiscards.has(key) || discardedKeys.has(key))return Promise.resolve();
    pendingDiscards.add(key);paintAll();
    return persist({discarded:[key]},()=>pendingDiscards.delete(key),()=>pendingDiscards.delete(key),'The event was not taken off the list.');
  }
  // A decision that left at once was refused: its chip returns where it was and the server's next list confirms it. A decision that
  // went through (or was decided elsewhere) drops what was kept for it.
  function signoffNotSaved(id){
    const kept=left.get(id);if(!kept)return false;
    for(const key of [...resolved])if(key.startsWith(`signoff:${id}:`))resolved.delete(key);
    if(!signoffs.some(s=>s.id===id))signoffs.splice(Math.min(kept.index,signoffs.length),0,kept.item);
    notSaved.add(id);paintSignoffs();return true;
  }
  function signoffDecided(id){left.delete(id);if(notSaved.delete(id))paintSignoffs();}
  // Sign-out: nothing read about this owner's Signoffs stays in the page.
  function forgetSignoffs(){
    left.clear();notSaved.clear();rememberedText='';
    try{localStorage.removeItem(rememberedKey);}catch(_){/* Nothing was kept. */}
    if(typeof sgForget==='function')sgForget();
  }
  // Opens a Signoff on the strip the way its chip does.
  function openSignoff(id){
    const host=[...signoffMounts.keys()].find(node=>node.isConnected),entry=host&&entries(host).find(item=>item.kind==='signoff' && item.id===id);
    if(!entry || !host)return false;
    void selectEntry(entry,host);return true;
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
  async function open(item){
    if(item.kind!=='signoff'){
      // Native/private read cursors clear the queue only after the conversation actually loads.
      // Legacy Telegram/capture entries have no read cursor: show their exact text before clearing.
      if(item.kind==='global' && !item.chat){
        await window.focusExpansion.open({title:item.agent_name,agentId:item.agent_id,mount(host,session){
          const message=document.createElement('p');message.className='attention-message';message.textContent=item.body || item.text || '';
          const button=document.createElement('button');button.type='button';button.className='btn-main';button.textContent='Open chat';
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
      ...(item.proposal_revision != null && item.payload_hash ? {expectedBinding:{signoff_id:item.signoff_id,proposal_revision:item.proposal_revision,payload_hash:item.payload_hash,actionable:item.actionable !== false}} : {})}, () => { void refreshSignoffs(false,['signoffs']); });
  }
  function dismiss(event){
    const target=event.target.closest('[data-attention-key]');
    const item=target && items.find(row=>row.id===target.dataset.attentionKey);
    if(!item)return;
    event.preventDefault();event.stopPropagation();
    void acknowledge(viewedIds(item),true);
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
      void open(item).catch(e=>failed(e,target));
    }
  }
  document.addEventListener('reminder-attempts-changed',()=>{if(signoffMounts.size)void refreshReminderRecovery();});
  document.addEventListener('reply-notifications-changed',()=>{if(signoffMounts.size)paintSignoffs();if(mounts.size || signoffMounts.size)void refresh();});
  if(typeof onTabBack==='function')onTabBack(()=>{if(mounts.size || signoffMounts.size)void refresh();void refreshSignoffs();if(signoffMounts.size)void refreshReminderRecovery();});
  if(typeof onChange==='function')onChange(['signoffs'],null,()=>{void refreshSignoffs(false,['signoffs']);if(mounts.size || signoffMounts.size)void refresh();});
  // Replies and other attention rows arrive as their own change kind; only the queue reads again, the chip sources do not.
  if(typeof onChange==='function')onChange(['attention'],null,()=>{if(mounts.size || signoffMounts.size)void refresh();});
  // signoffIcon: Chat's Signoff rows (signoffs.js sgChatMount) wear the same icon as the chips here.
  return {discardCalendar,signoffViewed,signoffNotSaved,signoffDecided,openSignoff,forgetSignoffs,signoffIcon,reminderViewed,refresh,refreshSignoffs,paintSignoffs,
    mountSignoffs(host,name,opener,filter){const calendarListener=()=>void refreshSignoffs(false,['calendar']);if(typeof calendarChanges!=='undefined')calendarChanges.add(calendarListener);signoffMounts.set(host,{name,opener,calendarListener,filter:typeof filter==='function'?filter:null});const resized=typeof ResizeObserver==='function'?new ResizeObserver(()=>fitChips(host)):null;resized?.observe(host);host.addEventListener('click',signoffClick);host.addEventListener('contextmenu',signoffContextMenu);armMinute();paintSignoffs();void refreshSignoffs(true);void refresh(true);void refreshReminderRecovery();
      if(!filter && typeof uiSpeed!=='undefined')void readSource(sources.signoffs,true).then(()=>{if(sources.signoffs.okAt && signoffMounts.has(host))uiSpeed.ready('focus');});
      return ()=>{resized?.disconnect();if(typeof calendarChanges!=='undefined')calendarChanges.delete(calendarListener);if(selected?.host===host)clearSelection(selected);signoffMounts.delete(host);host.removeEventListener('click',signoffClick);host.removeEventListener('contextmenu',signoffContextMenu);delete host._signoffHTML;if(!signoffMounts.size){clearTimeout(minuteTimer);for(const source of Object.values(sources))clearTimeout(source.timer);if(!mounts.size)clearTimeout(timer);}};},
    mount(host){mounts.add(host);host.addEventListener('click',clicks);host.addEventListener('contextmenu',dismiss);paint(host);void refresh(true);
    return ()=>{mounts.delete(host);host.removeEventListener('click',clicks);host.removeEventListener('contextmenu',dismiss);if(!mounts.size && !signoffMounts.size)clearTimeout(timer);};}};
})();
